"""One local process for reviewed plans, Pre decisions and cached transcription."""
import argparse
from datetime import datetime,timezone
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
import wave

from audio_injection_trial import inject_once,word_turn
from bridge_client import compact,BridgeError,OutcomeUnknown
from course_context import CourseContext, media_interval
from history_pages import find_live_history, find_saved_history
from lesson_material import MediaIndex, collect
from lesson_status import page_lines, question_group
from task_discovery import capture_plan, discover, full_view, inspect_card, training_page, visible_questions
from week_audit import stage_gate, summarize
from project_paths import SKILL
from screen_frames import display_adb,check_display_visible
from training_session import Session
from workflow_session import Runner,Paused,validate
from freeze_runtime import verify


def module(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    value=importlib.util.module_from_spec(spec);spec.loader.exec_module(value)
    return value


def spoken_choice(transcript,options):
    matches=[i for i,word in enumerate(options)
             if re.search(r'(?<![a-z])'+re.escape(word.lower())+r'(?![a-z])',transcript.lower())]
    return matches[0] if len(matches)==1 else None


def same_headword(selected,head):
    selected,head=selected.casefold().strip(),head.casefold().strip()
    if selected==head:return True
    if len(head)<2:return False
    # shortcut: only regular plurals are accepted; review irregular or other word changes separately.
    if head.endswith('y') and head[-2] not in 'aeiou':plural=head[:-1]+'ies'
    elif head.endswith(('s','x','z','ch','sh')):plural=head+'es'
    else:plural=head+'s'
    return selected==plural


def page_key(nodes):
    # Include the question and progress text, not just A/B/C; animation-only bounds may move.
    return sorted((str(n.get('text') or ''),str(n.get('description') or ''))
                  for n in nodes.values() if n.get('text') or n.get('description'))


def choices(nodes,bounds):
    left,top,right,bottom=bounds
    rows=[n for n in nodes.values() if n.get('text') and not n.get('password')
          and left<=n['bounds'][0]<right and top<n['bounds'][1]<bottom]
    rows.sort(key=lambda n:n['bounds'][1]);values=[n['text'] for n in rows]
    if len(values)!=3 or len(set(values))!=3:raise BridgeError('Expected three distinct inspected options')
    return values


def versions(skill):
    root=Path(__file__).resolve().parent
    files=[root/name for name in ('training_worker.py','workflow_session.py','bridge_client.py',
           'training_session.py','audio_injection_trial.py','target_audio_capture.py','screen_frames.py',
           'ucampus_readonly.py','lesson_status.py','lesson_material.py','course_context.py','task_discovery.py',
           'lesson_sources.py','history_pages.py','week_audit.py','usage_audit.py')]
    files.extend(skill/'scripts'/name for name in ('runtime.py','ucampus-control.py','make-speech.ps1','audio-parts.py'))
    return {str(p.resolve()):hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


class Worker:
    def __init__(self,session,runtime,args,receive,emit=print):
        self.session,self.client,self.runtime=session,session.client,runtime
        self.args,self.root,self.receive,self.emit=args,args.output,receive,emit
        self.model=None;self.sequence=0;self.request=0
        self.media_index=MediaIndex()
        self.parts=module('worker_audio_parts',args.skill/'scripts/audio-parts.py')
        if not hasattr(self.parts,'transcribe_parts'):raise ValueError('Use the bundled runtime with resident transcription support')
        self.initial_versions=versions(args.skill)
        self.root.mkdir(parents=True,exist_ok=False)
        self.started=time.monotonic()
        self.manifest={'started_at':datetime.now(timezone.utc).isoformat(),'versions':self.initial_versions,
                       'serial':runtime.serial(),'display_id':self.client.display_id,'uid':args.uid,
                       'display_deadline':args.display_deadline,'initialization_seconds':None}
        self.week_root=Path(getattr(args,'week_root',None) or self.root).resolve()
        if not self.root.resolve().is_relative_to(self.week_root) or self.week_root == Path(self.week_root.anchor):
            raise ValueError('Worker output must be inside its dedicated week directory')
        self.course=CourseContext(self,self.week_root,getattr(args,'materials',None) or self.week_root/'materials')
        self.save_manifest()

    def guard_input(self):
        self.check()
        if self.client.display_id:
            check_display_visible(self.runtime.adb,self.client)

    def save_manifest(self):
        (self.root/'manifest.json').write_text(json.dumps(self.manifest,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')

    def check(self,seconds=0):
        if (self.root/'pause.stop').exists():raise Paused('Worker pause requested')
        if self.args.display_deadline:
            end=datetime.fromisoformat(self.args.display_deadline)
            if (end-datetime.now(timezone.utc)).total_seconds()<seconds+30:
                raise BridgeError('Display lease cannot cover this stage; hand off at the current boundary')

    def warm(self):
        if self.model is None:
            from faster_whisper import WhisperModel
            began=time.monotonic()
            self.model=WhisperModel('base',device='cpu',compute_type='int8',local_files_only=True)
            self.manifest['asr_load_seconds']=round(time.monotonic()-began,3);self.save_manifest()

    def text(self,data):
        self.warm()
        segments,_=self.model.transcribe(data,language='en',beam_size=3,vad_filter=True,condition_on_previous_text=False)
        return ' '.join(s.text.strip() for s in segments).strip()

    def decide(self,runner,kind,options,extra):
        key=page_key(self.client.nodes);runner.observe()
        if page_key(self.client.nodes)!=key:raise BridgeError('Question changed before the decision request')
        self.request+=1;ident=secrets.token_hex(6)
        self.emit({'type':'decision','request_id':ident,'kind':kind,'choices':options,**extra})
        began=time.monotonic();answer=self.receive(600)
        if set(answer)!={'request_id','choice'} or answer['request_id']!=ident or answer['choice'] not in ('A','B','C'):
            raise BridgeError('Stale or malformed decision; no answer was clicked')
        runner.observe()
        if page_key(self.client.nodes)!=key:raise BridgeError('Question changed while waiting for a decision')
        self.event('decision',decision_kind=kind,seconds=round(time.monotonic()-began,3))
        return ord(answer['choice'])-ord('A')

    def event(self,kind,**values):
        with (self.root/'events.jsonl').open('a',encoding='utf-8') as stream:
            stream.write(json.dumps({'time':datetime.now(timezone.utc).isoformat(),'kind':kind,**values},ensure_ascii=False)+'\n')

    def transcribe_capture(self,source,stop,output):
        return self.parts.transcribe_parts(self.model,source,output,watch=True,stop=stop)

    def pre(self,command,directory):
        allowed={'command','capture','enter','start','start_at'}
        if set(command)-allowed or not isinstance(command.get('capture'),str):raise ValueError('Pre requires a capture path')
        if type(command.get('enter',False)) is not bool:raise ValueError('enter must be boolean')
        first=command.get('start_at',1)
        if type(first) is not int or not 1<=first<=7:raise ValueError('start_at must be 1..7')
        if command.get('enter') and ('start' in command or first!=1):raise ValueError('Do not re-enter a resumed recording')
        if not command.get('enter') and 'start' not in command:raise ValueError('Resume requires the inspected audio offset')
        source=Path(command['capture']).resolve(strict=True)
        ready=json.loads(source.with_name('ready.json').read_text(encoding='utf-8'))
        if ready.get('uid')!=self.args.uid or ready.get('mode')!='capture':raise ValueError('Wrong capture identity')
        def position():
            with wave.open(str(source),'rb') as wav:
                if (wav.getframerate(),wav.getnchannels(),wav.getsampwidth())!=(16000,1,2):raise ValueError('Expected mono PCM16 16 kHz capture')
                return wav.getnframes()/16000
        start=command.get('start',max(0,position()-.2))
        if type(start) not in (int,float) or not 0<=start<=position():raise ValueError('Invalid resume offset')
        before=position();time.sleep(.5)
        if position()<=before:raise BridgeError('Capture is not growing; no playback started')
        self.check(180);self.warm();directory.mkdir()
        runner=Runner(self.session,directory,directory,runtime=self.runtime,uid=self.args.uid,skill=self.args.skill)
        runner.stop=self.root/'pause.stop'
        report={'status':'running','completed_words':0,'in_flight':None}
        def save():
            report.update(bridge_reads=runner.reads,clicks=runner.clicks,
                          transition_reads=runner.transition_reads,rejected_clicks=runner.rejected_clicks)
            temp=directory/'checkpoint.tmp';temp.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
            temp.replace(directory/'checkpoint.json')
        def observe():self.check();runner.observe();return self.client.nodes
        def click(target,before):
            runner.click({'action':'click','before':[{'text':t} for t in before],'target':{'text':target}})
        def headword(selected):
            heads=[n['text'] for n in self.client.nodes.values()
                   if re.fullmatch(r'[A-Za-z]+(?:[ -][A-Za-z]+)*',str(n.get('text') or ''))
                   and 700<n['bounds'][1]<1100 and same_headword(selected,n['text'])]
            if len(heads)!=1:raise BridgeError('Recording headword changed')
            return heads[0]
        def wait_text(names,timeout=30):
            deadline=time.monotonic()+timeout
            while time.monotonic()<deadline:
                self.check()
                if runner.observe(wait_ms=150,during_wait=True):
                    found={n.get('text') for n in self.client.nodes.values() if n.get('enabled')} & set(names)
                    if found:return found
            raise BridgeError('Expected next state did not appear; do not replay')
        try:
            save()
            if command.get('enter'):
                # Warm the local model before measuring the first audio offset.
                start=max(0,position()-.2);observe();click('进入 Pre-listening',['进入 Pre-listening'])
            for number in range(first,8):
                self.check(90);report.update(in_flight=number,audio_start=start);save()
                deadline=time.monotonic()+35
                while time.monotonic()<deadline:
                    self.check()
                    if not runner.observe(wait_ms=150,during_wait=True):continue
                    nodes=self.client.nodes;data=self.parts.read_part(source,start,30)
                    import numpy as np
                    active=np.flatnonzero(np.abs(data)>.001)
                    if (active.size and len(data)-active[-1]>=8000
                            and any(n.get('text')=='点击播放' for n in nodes.values())):break
                    if source.with_name('result.json').exists():raise BridgeError('Capture ended before the current clip was complete')
                    time.sleep(.2)
                else:raise BridgeError('No completed audible short clip; inspect saved audio')
                options=choices(nodes,self.args.option_bounds)
                transcript=self.text(data);selected=spoken_choice(transcript,options)
                if selected is None:selected=self.decide(runner,'heard',options,{'transcript':transcript})
                word=options[selected];click(word,options);wait_text({'下一题'});click('下一题',[word,'下一题'])
                wait_text({'选出加粗单词或短语的释义'});meanings=choices(observe(),self.args.option_bounds)
                selected=self.decide(runner,'meaning',meanings,{'word':word})
                click(meanings[selected],meanings);wait_text({'下一题'});click('下一题',[meanings[selected],'下一题'])
                wait_text({'点击跟读'});observe();word=headword(word)
                speech=self.root/'speech';speech.mkdir(exist_ok=True)
                key=hashlib.sha256(word.encode()).hexdigest()[:16];audio=speech/(key+'.wav')
                if not audio.exists():
                    textfile=speech/(key+'.txt');textfile.write_text(word+'\n',encoding='utf-8')
                    began=time.monotonic()
                    speech_result=subprocess.run(['pwsh.exe','-NoProfile','-File',str(self.args.skill/'scripts/make-speech.ps1'),
                                                 '-TextPath',str(textfile),'-WavPath',str(audio)],check=True,
                                                 capture_output=True,text=True,encoding='utf-8',timeout=30)
                    self.event('speech_ready',backend=json.loads(speech_result.stdout)['backend'],
                               seconds=round(time.monotonic()-began,3))
                result=inject_once(self.session,self.runtime,audio,self.args.uid,directory/f'word-{number}',
                                   lambda:word_turn(self.session,audio,word,*self.args.xy))
                if not result.get('policy_released'):raise BridgeError('Input policy release unknown')
                found=wait_text({'下一题','进入While-listening'})
                report.update(completed_words=report['completed_words']+1,in_flight=None);save()
                self.event('word_complete',number=number,seconds=result.get('elapsed_seconds'),policy_released=True)
                if '进入While-listening' in found:
                    report['status']='complete';save();return report
                start=max(0,position()-.2)
                # The example sentence repeats the word; verify the heading on each refreshed snapshot.
                runner.click({'action':'click','before':[{'text':'Pre-listening'},{'text':'跟读单词或短语'},{'text':'下一题'}],
                              'target':{'text':'下一题'}},guard=lambda:headword(word))
            raise BridgeError('Unexpectedly many Pre words')
        except BaseException as error:
            report.update(status='paused' if isinstance(error,Paused) else 'needs_review',error=str(error));save();raise

    def run_plan(self,command,directory,metrics):
        plan=validate(command['plan'],self.root)
        self.check(sum(s.get('timeout',30) for s in plan['steps']))
        steps=plan['steps']
        captures=any(s['action']=='capture' for s in steps)
        course=getattr(self,'course',None)
        bound=bool(course and course.task and course.bound(full_view(self.client)))
        mode=command.get('material_mode','inline')
        if captures and bound and 'material_mode' not in command:
            source=course.source(self.client.last,fetch=False)
            mode='deferred' if source['status'] in ('available','linked') else 'grouped'
        if mode not in ('inline','grouped','deferred') or (not captures and 'material_mode' in command):
            raise ValueError('Use inline, grouped or deferred material_mode with a capture plan')
        if captures:metrics['material_mode']=mode
        live_asr=captures and mode!='deferred'
        if live_asr:self.warm()
        mutates=any(step['action']!='wait' for step in steps)
        if bound and mutates:
            pending=course.state.get('pending_plan') or course.state.get('pending_capture')
            if pending:
                return {'status':'needs_review','reason':'previous_plan_unconfirmed','checkpoint':pending}
            checkpoint=str(directory/'checkpoint.json')
            course.state['pending_plan']=checkpoint
            if captures:
                course.state.update(pending_capture=checkpoint,capture_steps={})
            course.save()
        def before_capture(index,step,view):
            origin=course.capture_binding(view)
            if origin:
                anchors=[selector[k] for selector in step['before'] for k in ('text','description') if k in selector]
                course.state['capture_steps'][str(index)]={'anchors':anchors,'origin':origin}
                attempts=course.state.setdefault('capture_attempts',[])
                if origin not in attempts:
                    attempts.append(origin)
                    del attempts[:-64]
                course.save()
        runner=Runner(self.session,directory,self.root,runtime=self.runtime,uid=self.args.uid,skill=self.args.skill,
                      capture_transcriber=self.transcribe_capture if live_asr else None,
                      before_capture=before_capture if bound and captures else None)
        runner.stop=self.root/'pause.stop'
        result=runner.run(plan)
        if captures:
            # The live runner exposes only a compact summary. Step receipts live in the checkpoint.
            receipt_file=directory/'checkpoint.json'
            receipt=json.loads(receipt_file.read_text(encoding='utf-8')) if receipt_file.is_file() else result
            files=[{'file':str(directory/f"step-{s['index']:02}"/'audio'/'capture.wav'),'seconds':s['audio_seconds'],
                    'index':s['index']} for s in receipt['steps'] if s['action']=='capture']
            if mode=='inline':
                result['transcripts']=[json.loads(line) for path in sorted(directory.glob('step-*/audio/transcript.jsonl'))
                                       for line in path.read_text(encoding='utf-8').splitlines()]
            else:
                result['captures']=[{'file':f['file'],'seconds':f['seconds']} for f in files]
        if bound:
            exits={'开始训练','继续训练','返回','关闭','听力','口语','历史训练','完成训练','提交训练','下一项','下一课',
                   '退出训练','提交本次训练','提交学习报告'}
            destination_change=any(s.get('target',{}).get(k) in exits for s in steps for k in ('text','description'))
            after=full_view(self.client)
            lines=page_lines(self.client.nodes.values())
            if not destination_change and '自适应训练' not in lines and (training_page(lines) or course.task['title'] in lines):
                course.remember(after)
            if captures:
                self.attach_captures(directory,receipt)
            if mutates:
                for field in ('pending_plan','pending_capture','capture_steps'):
                    course.state.pop(field,None)
                course.save()
        return result

    def attach_captures(self,directory,receipt):
        linked=0
        for step in receipt.get('steps',[]):
            if step.get('action')!='capture' or step.get('policy_released') is not True:
                continue
            index=step.get('index')
            if type(index) is not int or not 1<=index<=64:
                continue
            saved=self.course.state.get('capture_steps',{}).get(str(index),{})
            if saved.get('anchors') and saved.get('origin'):
                audio=directory/f'step-{index:02}'/'audio'/'capture.wav'
                bound=self.course.bind_capture(audio,saved['anchors'],origin=saved['origin'])
                linked+=int(bool(bound))
        return linked

    def materials(self, directory, prepare):
        view=full_view(self.client)
        source=self.course.source(view,fetch=prepare)
        if source['status']=='available' or not prepare or not self.course.bound(view):
            return source
        if self.course.state.get('pending_capture'):
            return {'status':'needs_review','reason':'capture_outcome_unconfirmed','checkpoint':self.course.state['pending_capture']}
        if self.course.capture_attempted(view):
            return {'status':'needs_review','reason':'previous_capture_needs_inspection'}
        opened=self.course.open_transcript(view)
        if opened is not None:
            if opened['status'] not in ('capture_needed','ambiguous'):
                return opened
            view=full_view(self.client)
            if not self.course.bound(view):
                return {'status':'needs_review','reason':'task_changed_while_opening_transcript'}
        plan=capture_plan(self.client.nodes,getattr(self.args,'player_bounds',None))
        if plan is None or not self.course.capture_binding(view):
            return {'status':'needs_review','reason':'no_identifiable_idle_player','material_status':source['status']}
        capture=self.run_plan({'plan':plan,'material_mode':'grouped'},directory,{})
        if capture['status']!='complete':return capture
        return self.course.source(full_view(self.client),fetch=False)

    def review(self, command, directory=None):
        allowed={'command','first','last','material','start','seconds','subtitle','subtitle_offset','prepare'}
        if (command.keys()-allowed or ('first' in command)!=('last' in command)
                or type(command.get('prepare',True)) is not bool):
            raise ValueError('Review accepts a complete pair of anchors and an optional material window')

        def visible_group():
            view = full_view(self.client)
            if 'first' in command:
                return view, question_group(self.client.nodes.values(), command['first'], command['last'])
            return view, visible_questions(self.client.nodes.values())

        try:
            auto='material' not in command
            if auto:
                source=self.materials(directory,command.get('prepare',True))
                if source['status']!='available':
                    return {'status':'needs_review','material':source}
            else:
                source={'material':command['material']}
            view, questions = visible_group()
            if auto and not self.course.matches_source(view,source):
                return {'status':'needs_review','reason':'task_changed_before_review'}
            if 'text' in source:
                material={k:source[k] for k in ('source','text','text_scope') if k in source}
            else:
                start,seconds,total=media_interval(source['material'],command.get('start',0),command.get('seconds'),self.media_index)
                material=collect(source['material'], start, seconds, subtitle=command.get('subtitle',source.get('subtitle')),
                                 subtitle_offset=command.get('subtitle_offset'),uid=self.args.uid,read_wav=self.parts.read_part,
                                 transcribe=self.text,media_index=self.media_index)
                if total is not None and start+seconds<total:
                    material.update(next_start=start+seconds,total_seconds=total)
            after, current = visible_group()
        except (OSError, ValueError, RuntimeError, ImportError, subprocess.TimeoutExpired) as error:
            return {'status': 'needs_review', 'reason': str(error)}
        if (view['window'] != after['window'] or questions != current
                or (auto and not self.course.matches_source(after,source))):
            return {'status': 'needs_review', 'reason': 'Question group changed during material collection'}
        return {'status': 'needs_review' if material['source'] == 'unavailable' else 'evidence_available',
                'snapshot_id': after['snapshot_id'], 'display_id': self.client.display_id,
                'questions': questions, 'material': material}

    def history(self, command):
        task=self.course.task or {}
        kind=command.get('kind') or task.get('kind')
        if kind is None:
            full_view(self.client)
            kind=inspect_card(self.client.nodes.values())['weekly']['kind']
        if kind not in ('listen','speak'):
            raise ValueError('Select the listening or speaking history')
        same=(task.get('kind')==kind and ('title' not in command or command['title']==task.get('title'))
              and ('task_id' not in command or command['task_id']==task.get('taskId')))
        query={'kind':kind,'title':command.get('title',task.get('title') if same else None),
               'task_id':command.get('task_id',task.get('taskId') if same else None),
               'answer_version':command.get('answer_version',task.get('ansVersion') if same else None),
               'max_pages':command.get('max_pages',12)}
        if 'task_id' not in command and 'answer_version' not in command and None in (query['task_id'],query['answer_version']):
            query.update(task_id=None,answer_version=None)
        cached=find_saved_history(self.week_root,**query)
        if cached['status'] in ('attempt_listed','report_visible'):
            return cached
        if cached.get('reason') in ('ambiguous','scope_mismatch','title_mismatch'):
            return cached
        view=full_view(self.client)
        current=inspect_card(self.client.nodes.values())['weekly']['kind']
        if current and current!=kind:
            route=discover(self.client,kind=kind,guard=self.guard_input)
            if route['status'] not in ('available','met','week_met'):
                return {'status':'unknown','reason':'track_navigation_unconfirmed'}
        if training_page(page_lines(self.client.nodes.values())):
            return {'status':'unknown','reason':'exercise_in_progress','snapshot_id':view['snapshot_id']}
        return find_live_history(self.client,guard=self.guard_input,**query)

    def recover(self,command):
        course=self.course
        entry=course.state.get('pending_entry')
        if entry:
            if (any(command[key]!=entry['task'].get(field) for key,field in
                    (('kind','kind'),('title','title'),('task_id','taskId'),('answer_version','ansVersion')) if key in command)
                    or ('checkpoint' in command and Path(command['checkpoint']).resolve()!=Path(entry.get('checkpoint','')).resolve())):
                return {'status':'unknown','reason':'pending_entry_does_not_match_requested_task'}
            return course.recover_entry()
        task=course.task
        tracked=course.state.get('pending_plan') or course.state.get('pending_capture')
        specified=command.get('checkpoint')
        if not task or not tracked:
            return {'status':'unknown','reason':'no_bound_pending_plan'}
        path=Path(tracked).resolve()
        if ((specified is not None and Path(specified).resolve()!=path) or path.name!='checkpoint.json'
                or not re.fullmatch(r'stage-[0-9]{3,}',path.parent.name) or not path.is_relative_to(self.week_root)):
            return {'status':'unknown','reason':'checkpoint_does_not_match_active_task'}
        for key,field in (('kind','kind'),('title','title'),('task_id','taskId'),('answer_version','ansVersion')):
            if key in command and command[key]!=task.get(field):
                return {'status':'unknown','reason':'identity_does_not_match_active_task'}
        state={}
        if path.is_file() and path.stat().st_size<=1_048_576:
            state=json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(state,dict):
            return {'status':'unknown','reason':'invalid_checkpoint'}
        view=full_view(self.client)
        proof=None
        if (state.get('status')=='complete' and state.get('in_flight') is None and type(state.get('total')) is int and 1<=state['total']<=64 and
                state.get('completed')==state['total']==len(state.get('steps',[]))):
            if course.state.get('pending_capture') and not course.bound(view):
                return {'status':'unknown','reason':'completed_capture_page_changed'}
            self.attach_captures(path.parent,state)
            proof='plan_completed'
        elif (state.get('status') in ('paused','needs_review') and state.get('in_flight') is None
                and not state.get('pending_click') and type(state.get('total')) is int
                and type(state.get('completed')) is int and isinstance(state.get('steps'),list)
                and 0<=state['completed']==len(state['steps'])<state['total']<=64):
            self.attach_captures(path.parent,state)
            proof='between_steps'
        elif state.get('pending_click') and path.is_file():
            observed=self.client.reconcile(str(path))
            same=course.bound(self.client.last)
            weekly=observed.get('weekly',{})
            before=course.state.get('done_before')
            advanced=(type(before) is int and weekly.get('kind')==task['kind'] and
                      type(weekly.get('done')) is int and weekly['done']>before)
            if (observed['status']=='expected_state_visible' and observed.get('original_anchors_visible') is False
                    and (same or advanced)):
                proof='weekly_count_advanced' if advanced else 'expected_state_visible'
        target=(state.get('pending_click') or {}).get('target',{})
        final_submit=any(target.get(field) in ('提交训练','完成训练','提交本次训练','提交学习报告') for field in ('text','description'))
        if proof is None and final_submit and task.get('taskId') is not None and task.get('ansVersion') is not None:
            verdict=self.history(command)
            if verdict['status'] in ('report_visible','attempt_listed'):
                proof=verdict['status']
        if proof is None:
            return {'status':'unknown','reason':'no_verified_outcome','checkpoint':str(path)}
        label=task['kind']+':'+str(task.get('taskId') or task['title'])
        self.event('week_recovered',task=label,checkpoint=str(path),proof=proof)
        for field in ('pending_plan','pending_capture','capture_steps'):
            course.state.pop(field,None)
        course.save()
        return {'status':'recovered','proof':proof,'checkpoint':str(path)}

    def execute(self,command):
        course=getattr(self,'course',None)
        if course is None or (isinstance(command,dict) and command.get('command')=='week_status'):
            return self.execute_command(command)
        with course.operation() as acquired:
            if not acquired:
                return {'result':{'status':'paused','reason':'worker_busy'}}
            return self.execute_command(command)

    def execute_command(self,command):
        if not isinstance(command,dict):raise ValueError('Expected a command object')
        command=dict(command)
        kind=command.get('command')
        purpose=command.pop('purpose','recovery' if kind in ('recover','reconcile','history') else 'training')
        if purpose not in ('training','recovery','debug'):raise ValueError('Unknown timing purpose')
        week_root=getattr(self,'week_root',self.root)
        course=getattr(self,'course',None)
        if kind=='week_status' and not command.keys()-{'command','task','filter_purpose'}:
            return {'result':summarize(week_root,task=command.get('task'),purpose=command.get('filter_purpose'),
                                       usage_logs=getattr(self.args,'usage_log',()) or ())}
        self.check()
        if versions(self.args.skill)!=self.initial_versions:raise BridgeError('Runtime files changed; restart from a fresh observed boundary')
        if kind=='observe' and set(command)=={'command'}:return self.client.observe()
        readonly=(kind in ('weekly','reconcile','transcribe','history','discover','recover') or
                  (kind=='review' and ('material' in command or command.get('prepare') is False)) or
                  (kind=='materials' and not command.get('prepare',False)))
        if course and course.state.get('pending_entry') and kind!='next_task' and not readonly:
            return {'result':{'status':'needs_review','reason':'task_entry_outcome_unconfirmed'}}
        if course and course.task and not readonly:
            pending=course.state.get('pending_plan') or course.state.get('pending_capture')
            if pending:
                return {'result':{'status':'needs_review','reason':'previous_plan_unconfirmed','checkpoint':pending}}
        gate=stage_gate(week_root,max_active_seconds=getattr(self.args,'max_active_seconds',None),
                        max_consecutive_failures=getattr(self.args,'max_consecutive_failures',None),
                        read_only=readonly,recovery=kind in ('history','discover'))
        if not gate['allowed']:
            return {'result':{'status':'paused','reason':gate['reason'],'budget':gate}}
        self.sequence+=1;directory=self.root/f'stage-{self.sequence:03}'
        began=time.monotonic();started=datetime.now(timezone.utc).isoformat();requests=self.request
        metrics={}
        def task_name():
            task=course.task if course else None
            return (task['kind']+':'+str(task.get('taskId') or task['title'])) if task else None
        stage_task=None if kind in ('discover','next_task') else task_name()
        self.event('stage_started',stage=self.sequence,stage_kind=kind,purpose=purpose,started_at=started,
                   task=stage_task,read_only=readonly)
        try:
            if kind=='pre':
                bound=bool(course and course.task and course.bound(full_view(self.client)))
                result=self.pre(command,directory)
                if bound:
                    view=full_view(self.client)
                    if training_page(page_lines(self.client.nodes.values())):course.remember(view)
            elif kind=='weekly' and set(command)=={'command'}:result=self.client.weekly()
            elif kind=='reconcile' and set(command)=={'command','checkpoint'}:result=self.client.reconcile(command['checkpoint'])
            elif kind in ('discover','next_task') and not command.keys()-{'command','kind'}:
                result=course.locate(command.get('kind'),kind=='next_task')
                if result.get('task'):
                    task=result['task'];stage_task=task['kind']+':'+str(task.get('taskId') or task['title'])
            elif kind=='history' and not command.keys()-{'command','kind','title','task_id','answer_version','max_pages'}:
                result=self.history(command)
            elif kind=='recover' and not command.keys()-{'command','checkpoint','kind','task_id','answer_version','title','max_pages'}:
                result=self.recover(command)
            elif kind=='materials' and not command.keys()-{'command','prepare'} and type(command.get('prepare',False)) is bool:
                result=self.materials(directory,command.get('prepare',False))
                result={k:v for k,v in result.items() if k!='_page'}
            elif kind=='review':
                result=self.review(command,directory)
                material=result.get('material',{})
                metrics={'result_status':result['status'],'visible_rows':len(result.get('questions',[])),
                         'material_source':material.get('source')}
                if 'asr_intervals' in material:
                    metrics['asr_audio_seconds']=round(sum(b-a for a,b in material['asr_intervals']),3)
                if 'subtitle_index_reused' in material:
                    metrics['subtitle_index_reused']=material['subtitle_index_reused']
            elif kind=='plan' and command.keys() in ({'command','plan'}, {'command','plan','material_mode'}):
                result=self.run_plan(command,directory,metrics)
            elif kind=='transcribe' and set(command)=={'command','wav','start','seconds'}:
                if type(command['start']) not in (int,float) or command['start']<0 or type(command['seconds']) not in (int,float) or not 1<=command['seconds']<=90:
                    raise ValueError('Transcribe one bounded 1..90 second interval')
                result={'transcript':self.text(self.parts.read_part(Path(command['wav']).resolve(strict=True),command['start'],command['seconds']))}
            else:raise ValueError('Unknown worker command or invalid fields')
            if 'status' in result:metrics['result_status']=result['status']
            self.event('stage_complete',stage=self.sequence,stage_kind=kind,purpose=purpose,started_at=started,
                       seconds=round(time.monotonic()-began,3),decision_requests=self.request-requests,task=stage_task,**metrics)
            return {'stage':self.sequence,'result':result,'evidence':str(directory if directory.exists() else self.root)}
        except BaseException as error:
            self.event('stage_failed',stage=self.sequence,stage_kind=kind,purpose=purpose,started_at=started,
                       seconds=round(time.monotonic()-began,3),decision_requests=self.request-requests,task=stage_task,
                       result_status='paused' if isinstance(error,(Paused,EOFError)) else 'needs_review',error=str(error));raise


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--uid',type=int,required=True)
    parser.add_argument('--port',type=int,default=8794)
    parser.add_argument('--display-id',type=int,required=True)
    parser.add_argument('--capture-display-id',type=int,required=True)
    parser.add_argument('--xy',type=int,nargs=2,required=True)
    parser.add_argument('--option-bounds',type=int,nargs=4,required=True)
    parser.add_argument('--week-root',type=Path,help='Week directory containing all runs and the private lesson context')
    parser.add_argument('--materials',type=Path,help='Local course exports, subtitles or media; defaults to WEEK/materials')
    parser.add_argument('--player-bounds',type=int,nargs=4,help='Previously inspected unlabeled play control')
    parser.add_argument('--max-active-seconds',type=float,help='Check accumulated week time before the next training action')
    parser.add_argument('--max-consecutive-failures',type=int,help='Pause the next training action after this many failures')
    parser.add_argument('--usage-log',action='append',type=Path,default=[],help='Local Codex or DSH usage log for week_status')
    parser.add_argument('--skill',type=Path,default=SKILL)
    lease=parser.add_mutually_exclusive_group(required=True)
    lease.add_argument('--display-unlimited',action='store_true',help='Owned scrcpy was started without --time-limit; close it after the job')
    lease.add_argument('--display-deadline',help='Actual scrcpy expiry, ISO timestamp with timezone')
    args=parser.parse_args();args.output=args.output.resolve();args.skill=args.skill.resolve(strict=True)
    args.week_root=(args.week_root or args.output).resolve()
    if not args.output.is_relative_to(args.week_root) or args.week_root==Path(args.week_root.anchor):
        parser.error('Use an output inside its dedicated week directory')
    if args.materials and not (args.materials.is_dir() or args.materials.is_file()):
        parser.error('The explicit material directory or export must exist')
    if args.max_active_seconds is not None and (not math.isfinite(args.max_active_seconds) or args.max_active_seconds<=0):
        parser.error('The active time budget must be finite and positive')
    if args.max_consecutive_failures is not None and args.max_consecutive_failures<1:
        parser.error('The failure limit must be positive')
    if any(not f.is_file() for f in args.usage_log):parser.error('Select existing local usage logs')
    if args.output.exists() or args.uid<10000 or args.display_id<=0:parser.error('Use a fresh output, inspected UID and secondary display')
    if not (100<args.xy[0]<1340 and 600<args.xy[1]<2900):parser.error('Inspected 1440x3200 recording coordinates required')
    if os.environ.get('UCAMPUS_RECORDING_SIZE')!='1440x3200':parser.error('Set UCAMPUS_RECORDING_SIZE=1440x3200 after inspecting this layout')
    for l,t,r,b in (args.option_bounds,args.player_bounds or args.option_bounds):
        if not (0<=l<r<=1440 and 0<=t<b<=3200):parser.error('Invalid inspected control bounds')
    if args.display_deadline and datetime.fromisoformat(args.display_deadline).tzinfo is None:parser.error('Display deadline needs a timezone')
    began=time.monotonic()
    verify(Path(__file__).parent)
    sys.path.insert(0,str(args.skill/'scripts'));import runtime
    serial=runtime.serial()
    package=runtime.adb('shell','pm','list','packages','-U','cn.unipus.cloud').decode()
    if re.findall(r'^package:cn\.unipus\.cloud\s+uid:(\d+)\s*$',package,re.M)!=[str(args.uid)]:
        raise BridgeError('Application UID does not match the selected device')
    forwards=runtime.adb('forward','--list').decode().splitlines()
    if not any(row.split()[:2]==[serial,f'tcp:{args.port}'] for row in forwards):raise BridgeError('Bridge forward does not belong to the selected device')
    control=module('worker_control',args.skill/'scripts/ucampus-control.py');session=Session(control,args.port,args.display_id)
    messages=queue.Queue()
    def reader():
        for line in sys.stdin:messages.put(line)
        messages.put(None)
        if args.output.is_dir():(args.output/'pause.stop').touch(exist_ok=True)
    threading.Thread(target=reader,daemon=True).start()
    def receive(timeout):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            worker.check()
            try:line=messages.get(timeout=.2)
            except queue.Empty:continue
            if line is None:raise EOFError('Input closed; no pending action was replayed')
            if len(line)>65536:raise ValueError('Command too large')
            return json.loads(line)
        raise Paused('Decision/command wait timed out; inspect checkpoint')
    def emit(value):print(json.dumps(value,ensure_ascii=False),flush=True)
    try:
        control.adb=display_adb(control.adb,session.client,capture_id=args.capture_display_id)
        check_display_visible(runtime.adb,session.client);session.client.observe()
        worker=Worker(session,runtime,args,receive,emit)
        worker.manifest.update(initialization_seconds=round(time.monotonic()-began,3),
                               initialized_at=datetime.now(timezone.utc).isoformat())
        worker.save_manifest()
        emit({'type':'ready','output':str(args.output),'display_id':args.display_id,'uid':args.uid})
        while True:
            command=receive(1800)
            if command=={'command':'close'}:emit({'type':'closed'});break
            try:
                result=worker.execute(command)
            except OutcomeUnknown as error:
                if not any(worker.course.state.get(k) for k in ('pending_entry','pending_plan','pending_capture')):
                    raise
                emit({'type':'needs_review','error':str(error),'next':'recover'})
                continue
            emit({'type':'complete',**result})
    except (EOFError,Paused) as error:
        emit({'type':'paused','error':str(error)});raise SystemExit(2)
    except Exception as error:
        emit({'type':'needs_review','error':str(error),'next':'Read current state; never replay uncertain actions'})
        raise SystemExit(1)
    finally:session.client.close()


if __name__=='__main__':main()
