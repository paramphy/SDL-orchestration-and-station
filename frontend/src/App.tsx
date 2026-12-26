import {useCallback,useEffect,useLayoutEffect,useRef,useState} from 'react'
import type {FormEvent,ReactNode} from 'react'
import {Link,NavLink,Route,Routes,useLocation} from 'react-router-dom'
import {Activity,AlertCircle,ArrowRight,Boxes,CheckCircle2,ChevronLeft,ChevronRight,Clock,Cpu,Database,FlaskConical,Gauge,LayoutDashboard,LoaderCircle,Menu,Pause,Play,RefreshCw,RotateCcw,Settings,SkipForward,Square,Upload} from 'lucide-react'
import {api} from './api'
import {DataPage,SettingsPage} from './WorkspacePages'
import type {Campaign,CampaignExperimentsPage,CampaignFolder,Experiment,Health,Instrument,Machine,PlannedStep,SessionUser,Task} from './types'

const PAGE_SIZE=10

type OutputConflictPrompt = {
 scope:'campaign'|'standalone'
 campaign_id?:string
 experiment_id:string
 experiment_name:string
 task_id:string
 task_name:string
 destination:string
 error:string
}

const nav=[['/','Dashboard',LayoutDashboard],['/campaigns','Campaigns',FlaskConical],['/experiments','Experiments',Activity],['/machines','Machines',Cpu],['/instruments','Instruments',Boxes],['/tasks','Tasks & Queue',Gauge],['/data','Data',Database],['/settings','Settings',Settings]] as const
const normalized=(value?:string|null)=>String(value||'unknown').trim().toLowerCase().replace(/[- ]/g,'_')
const niceStatus=(value?:string|null)=>normalized(value).replace(/_/g,' ')
const heartbeat=(value?:string|null)=>{if(!value)return'No heartbeat received';const date=new Date(value);return Number.isNaN(date.getTime())?'Invalid timestamp':date.toLocaleString()}
const instrumentState=(item:Instrument)=>{const raw=normalized(item.status);if(['error','fault','failed','needs_attention'].includes(raw))return'error';if(raw==='unavailable')return'unavailable';if(raw==='unknown')return'unknown';if(item.is_alive===true)return'online';if(item.is_alive===false)return'offline';if(['online','ready','idle','available','connected','busy','running'].includes(raw))return'online';return'offline'}

function Pill({value}:{value:string}){return <span className={'pill '+normalized(value)}>{value}</span>}
function Empty({children}:{children:ReactNode}){return <div className="empty">{children}</div>}
function Stat({icon,label,value,hint}:{icon:ReactNode;label:string;value:number;hint:string}){return <div className="stat"><div>{icon}</div><small>{label}</small><strong>{value.toLocaleString()}</strong><em>{hint}</em></div>}
function PageHeading({title,description,aside}:{title:string;description:string;aside?:ReactNode}){return <div className="intro"><div><h2>{title}</h2><p>{description}</p></div>{aside}</div>}

function Pagination({offset,limit,total,onChange}:{offset:number;limit:number;total:number;onChange:(next:number)=>void}){
 const pages=Math.max(1,Math.ceil(total/limit))
 const current=Math.floor(offset/limit)+1
 return <div className="pagination">
  <span>Showing {total===0?0:offset+1}–{Math.min(offset+limit,total)} of {total.toLocaleString()} experiments</span>
  <div>
   <button className="action" disabled={offset===0} onClick={()=>onChange(Math.max(0,offset-limit))}><ChevronLeft size={14}/> Previous</button>
   <span className="page-count">Page {current} of {pages}</span>
   <button className="action" disabled={offset+limit>=total} onClick={()=>onChange(offset+limit)}>Next <ChevronRight size={14}/></button>
  </div>
 </div>
}

function WorkflowDiagram({tasks,plannedSteps=[]}:{tasks:Task[];plannedSteps?:PlannedStep[]}){
 const plan=plannedSteps.length?plannedSteps:tasks.map(t=>({step_id:t.step_id||t.task_id,name:t.name,operation:t.operation||'',machine_id:t.machine_id||''}))
 if(!plan.length)return <div className="workflow-empty">The experiment workflow plan is unavailable.</div>
 const latest=new Map<string,Task>()
 tasks.forEach(task=>{if(task.step_id)latest.set(task.step_id,task)})
 const stages=plan.map((step,index)=>{
  const task=latest.get(step.step_id)
  const state=normalized(task?.status)
  const kind=state==='completed'?'completed':state==='running'?'running':state==='failed'||state==='blocked'?'failed':state==='pending'||state==='waiting_for_operator'||state==='waiting_for_station'?'waiting':state==='cancelled'?'skipped':'upcoming'
  const label=state==='waiting_for_station'?'Waiting for station':kind==='waiting'?'Awaiting operator':kind==='upcoming'?'Not yet issued':kind==='skipped'?'Not executed':niceStatus(task?.status)
  const Icon=kind==='completed'?CheckCircle2:kind==='running'?LoaderCircle:kind==='failed'?AlertCircle:Clock
  return {step,task,index,kind,label,Icon}
 })
 const completed=stages.filter(stage=>stage.kind==='completed').length
 const percent=Math.round(completed/plan.length*100)
 return <div className="workflow-wrap">
  <div className="workflow-progress-label"><span>{completed} of {plan.length} workflow steps completed</span><span>{percent}%</span></div>
  <div className="workflow-progress"><span style={{width:percent+'%'}}/></div>
  <div className="workflow-track" role="list" aria-label="Experiment workflow">
   {stages.map(({step,task,index,kind,label,Icon})=><div className="workflow-step-group" key={step.step_id}>
    <div className={'workflow-step '+kind} role="listitem">
     <div className="workflow-step-icon"><Icon size={17}/></div>
     <b>{step.name||step.operation||('Step '+(index+1))}</b>
     <span className="workflow-step-status">{label}</span>
     <small>{step.operation||'Operation'}</small>
     {step.machine_id&&<small>{step.machine_id}</small>}
     {task?.error&&<small className="workflow-error">{task.error}</small>}
    </div>
    {index<stages.length-1&&<ArrowRight className="workflow-arrow" size={16}/>}
   </div>)}
  </div>
 </div>
}

function TaskRows({tasks}:{tasks:Task[]}){
 return <div className="task-list">
  {tasks.length?tasks.map(task=><div className="task-row" key={task.task_id}>
   <div className="task-row-main">
    <b>{task.name}</b><small>{task.machine_id||'Station unknown'} · {task.task_id}</small>
    {normalized(task.status)==='waiting_for_station'&&<small className="waiting">Waiting for station — this task will be issued when the machine and instrument have fresh heartbeats.</small>}
    {normalized(task.status)==='pending'&&<small className="waiting">Pending — station may be waiting for sample-loading confirmation.</small>}
    {task.error&&<small className="error-text">{task.error}</small>}
    {task.output_files?.length?<small>Outputs: {task.output_files.join(', ')}</small>:null}
   </div>
   <Pill value={niceStatus(task.status)}/>
  </div>):<Empty>No instrument tasks issued yet.</Empty>}
 </div>
}

function ExperimentCard({experiment,actionBusy,onStandaloneControl,onStandaloneRetry,onDemoTaskAction}:{experiment:Experiment;actionBusy:string;onStandaloneControl:(id:string,action:'start'|'pause'|'resume'|'stop'|'reopen')=>void;onStandaloneRetry:(id:string)=>void;onDemoTaskAction:(taskId:string,action:'confirm'|'complete')=>void}){
 const state=normalized(experiment.status)
 const campaignManaged=Boolean(experiment.campaign_id)
 const terminal=['completed','stopped','aborted','skipped'].includes(state)
 const latestTask=(experiment.tasks||[])[(experiment.tasks||[]).length-1]
 const schedulerRetryable=state==='needs_attention'&&Boolean(experiment.scheduler_error)
 const retryable=schedulerRetryable||(state==='needs_attention'&&!!latestTask&&!latestTask.output_conflict&&['failed','blocked','cancelled'].includes(normalized(latestTask.status)))
 const busy=Boolean(actionBusy)
 return <section className="panel experiment-card">
  <div className="experiment-head">
   <div><h3>{experiment.name||experiment.source_experiment_id||experiment.experiment_id}</h3><small>{experiment.source_experiment_id||experiment.experiment_id}{experiment.campaign_id?' · '+experiment.campaign_id:''}</small></div>
   <Pill value={niceStatus(state)}/>
  </div>
  {campaignManaged&&<p className="managed-note">Managed by campaign {experiment.campaign_id}. Use the Campaigns tab for execution controls.</p>}
  {experiment.scheduler_error&&<div className="error refresh-error" role="alert"><AlertCircle size={17}/><div><b>Scheduling needs attention</b><p>{experiment.scheduler_error}</p></div></div>}
  {!campaignManaged&&<div className="experiment-control-panel">
   <div className="experiment-control-heading"><b>Experiment controls</b><small>{state==='paused'?'Workflow paused — no new tasks will be issued.':state==='stopped'||state==='aborted'?'Workflow stopped — progress is preserved. Reopen to continue.':state==='needs_attention'?'An operator decision is required before this experiment can continue.':state==='completed'?'All experiment steps completed.':state==='running'?'Workflow running; stations execute their tasks independently.':'Ready for standalone execution.'}</small></div>
   <div className="experiment-actions">
    <button className="action primary" disabled={busy||!['ready','planned'].includes(state)} onClick={()=>onStandaloneControl(experiment.experiment_id,'start')}><Play size={13}/> Run</button>
    <button className="action" disabled={busy||state!=='running'} onClick={()=>onStandaloneControl(experiment.experiment_id,'pause')}><Pause size={13}/> Pause</button>
    <button className="action primary" disabled={busy||state!=='paused'} onClick={()=>onStandaloneControl(experiment.experiment_id,'resume')}><Play size={13}/> Resume</button>
    {(state==='stopped'||state==='aborted')&&<button className="action primary" disabled={busy} onClick={()=>onStandaloneControl(experiment.experiment_id,'reopen')}><Play size={13}/> Reopen</button>}
    <button className="action danger" disabled={busy||terminal} onClick={()=>onStandaloneControl(experiment.experiment_id,'stop')}><Square size={12}/> Stop</button>
    {retryable&&<button className="action primary" disabled={busy} onClick={()=>onStandaloneRetry(experiment.experiment_id)}><RotateCcw size={13}/>{schedulerRetryable?'Retry workflow':'Retry last step'}</button>}
   </div>
  </div>}
  <WorkflowDiagram tasks={experiment.tasks||[]} plannedSteps={experiment.planned_steps||[]}/>
  <TaskRows tasks={experiment.tasks||[]}/>
  {(experiment.tasks||[]).filter(task=>task.machine_id==='DEMO-PC'&&(normalized(task.status)==='pending'||normalized(task.status)==='running')).map(task=><div className="demo-controls" key={'demo-'+task.task_id}>
   <div><b>Demo station simulator</b><small>These controls only update the software demo; they do not contact hardware.</small></div>
   <div className="task-state-actions">
    {normalized(task.status)==='pending'&&<button className="action primary" disabled={busy} onClick={()=>onDemoTaskAction(task.task_id,'confirm')}>Confirm sample loaded</button>}
    {normalized(task.status)==='running'&&<button className="action" disabled={busy} onClick={()=>onDemoTaskAction(task.task_id,'complete')}>Simulate completion</button>}
   </div>
  </div>)}
 </section>
}

function CampaignControls({campaign,busy,onAction}:{campaign:Campaign;busy:boolean;onAction:(id:string,action:'start'|'pause'|'resume'|'stop'|'restart')=>void}){
 const state=normalized(campaign.status)
 return <div className="campaign-actions">
  <button className="action primary" disabled={busy||state!=='imported'} onClick={()=>onAction(campaign.campaign_id,'start')}><Play size={13}/> Start campaign</button>
  <button className="action" disabled={busy||state!=='running'} onClick={()=>onAction(campaign.campaign_id,'pause')}><Pause size={13}/> Pause</button>
  <button className="action primary" disabled={busy||state!=='paused'} onClick={()=>onAction(campaign.campaign_id,'resume')}><Play size={13}/> Resume</button>
  {(state==='stopped'||state==='aborted')&&<button className="action primary" disabled={busy} onClick={()=>onAction(campaign.campaign_id,'restart')}><Play size={13}/> Restart campaign</button>}
  <button className="action danger" disabled={busy||['completed','stopped'].includes(state)} onClick={()=>onAction(campaign.campaign_id,'stop')}><Square size={12}/> Stop campaign</button>
 </div>
}
function CampaignSummaryCard({campaign,busy,onAction,onSelect,showExperimentDetails=true,showWorkflow=true}:{campaign:Campaign;busy:boolean;onAction:(id:string,action:string)=>void;onSelect:(id:string)=>void;showExperimentDetails?:boolean;showWorkflow?:boolean}){
 const counts=campaign.counts
 const progress=counts.total?Math.round(counts.completed/counts.total*100):0
 const failed=campaign.current_failure
 const current=campaign.current_experiment
 return <section className="panel campaign-card">
  <div className="campaign-card-head">
   <div><h3>{campaign.name}</h3><small>{campaign.source_campaign_id||campaign.campaign_id} · Run {campaign.run_number||1} · {campaign.campaign_id}</small></div>
   <Pill value={niceStatus(campaign.status)}/>
  </div>
  {campaign.description&&<p>{campaign.description}</p>}
  {showExperimentDetails&&<div className="campaign-stats">
   <div><b>{counts.total}</b><small>Total</small></div><div><b>{counts.completed}</b><small>Completed</small></div><div><b>{counts.running}</b><small>Running</small></div><div><b>{counts.remaining}</b><small>Remaining</small></div>
  </div>}
  <div className="campaign-progress-meta"><span>{showExperimentDetails?`${counts.completed} of ${counts.total} experiments completed`:'Campaign progress'}</span><b>{progress}%</b></div>
  <div className="campaign-progress"><span style={{width:progress+'%'}}/></div>
  {showExperimentDetails&&current&&<div className="current-experiment"><small>Current experiment</small><b>{current.name||current.source_experiment_id||current.experiment_id}</b><small>{current.source_experiment_id||current.experiment_id}</small><Pill value={niceStatus(current.status)}/></div>}
  {showWorkflow&&campaign.current_experiment_detail&&<div className="campaign-current-workflow">
   {!showExperimentDetails&&current&&<div className="current-experiment">
    <small>Current experiment workflow</small>
    <b>{current.name||current.source_experiment_id||current.experiment_id}</b><small>{current.source_experiment_id||current.experiment_id}</small>
    <Pill value={niceStatus(current.status)}/>
   </div>}
   <WorkflowDiagram tasks={campaign.current_experiment_detail.tasks||[]} plannedSteps={campaign.current_experiment_detail.planned_steps||[]}/>
  </div>}
  {showExperimentDetails&&(campaign.upcoming_experiments||[]).length>0&&<div className="upcoming-list">
   <b>Up next</b>
   {(campaign.upcoming_experiments||[]).map(item=><div className="upcoming-row" key={item.experiment_id}>
    <span>{item.name||item.source_experiment_id||item.experiment_id}</span><small>{item.source_experiment_id||item.experiment_id} · #{item.campaign_order}</small>
   </div>)}
  </div>}
  {showExperimentDetails&&failed&&<div className="failure-panel">
   <div className="failure-heading"><AlertCircle size={17}/><b>Experiment needs attention</b></div>
   <b>{failed.experiment_name||failed.source_experiment_id||failed.experiment_id} · {failed.task_name}</b>
   <small>{failed.task_id?failed.task_id+' · ':''}{failed.status}</small>
   <p>{failed.error||'The station reported a failure without an error description.'}</p>
   {failed.kind!=='output_conflict'&&<div className="failure-actions">
    <button className="action primary" disabled={busy} onClick={()=>onAction(campaign.campaign_id,'retry:'+failed.experiment_id)}><RotateCcw size={13}/>{failed.kind==='scheduler_error'?'Retry workflow':'Retry experiment'}</button>
    <button className="action" disabled={busy} onClick={()=>onAction(campaign.campaign_id,'skip:'+failed.experiment_id)}><SkipForward size={13}/> Skip experiment</button>
   </div>}
  </div>}
  <CampaignControls campaign={campaign} busy={busy} onAction={onAction}/>
  {showExperimentDetails&&<div className="campaign-card-footer"><button className="text-action" onClick={()=>onSelect(campaign.campaign_id)}>View campaign experiments</button></div>}
 </section>
}

function WorkspaceApp({user,onLogout}:{user:SessionUser;onLogout:()=>void}){
 const [machines,setMachines]=useState<Machine[]>([])
 const [instruments,setInstruments]=useState<Instrument[]>([])
 const [health,setHealth]=useState<Health|null>(null)
 const [experiments,setExperiments]=useState<Experiment[]>([])
 const [experimentTotal,setExperimentTotal]=useState(0)
 const [experimentOffset,setExperimentOffset]=useState(0)
 const [tasks,setTasks]=useState<Task[]>([])
 const [campaigns,setCampaigns]=useState<Campaign[]>([])
 const [campaignFolders,setCampaignFolders]=useState<CampaignFolder[]>([])
 const [campaignFoldersLoading,setCampaignFoldersLoading]=useState(false)
 const [campaignFoldersError,setCampaignFoldersError]=useState('')
 const [campaignPage,setCampaignPage]=useState<CampaignExperimentsPage|null>(null)
 const [selectedCampaign,setSelectedCampaign]=useState('')
 const [campaignOffset,setCampaignOffset]=useState(0)
 const [campaignIdInput,setCampaignIdInput]=useState('')
 const [outputPolicy,setOutputPolicy]=useState<'new_folder'|'replace_existing'>('new_folder')
 const [yamlFile,setYamlFile]=useState<File|null>(null)
 const [notice,setNotice]=useState('')
 const [error,setError]=useState('')
 const [loading,setLoading]=useState(true)
 const [updated,setUpdated]=useState<Date|null>(null)
 const [mobile,setMobile]=useState(false)
 const [busyAction,setBusyAction]=useState('')
 const [outputConflict,setOutputConflict]=useState<OutputConflictPrompt|null>(null)
 const loc=useLocation()
 const scrollBeforeRefresh=useRef<number|null>(null)
 const refreshInFlight=useRef(false)

 useLayoutEffect(()=>{if(scrollBeforeRefresh.current!==null){window.scrollTo(0,scrollBeforeRefresh.current);scrollBeforeRefresh.current=null}},[machines,instruments,experiments,tasks,campaigns])

 const load=useCallback(async()=>{
  if(refreshInFlight.current)return
  refreshInFlight.current=true
  try{
   const [m,i,h,e,t,c]=await Promise.all([
    api.machines(),api.instruments(),api.health(),api.experiments(experimentOffset,PAGE_SIZE),api.tasks(),api.campaigns()
   ])
   scrollBeforeRefresh.current=window.scrollY
   setMachines(m);setInstruments(i);setHealth(h);setExperiments(e.experiments);setExperimentTotal(e.total)
   setTasks(t);setCampaigns(c);setUpdated(new Date());setError('')
   const campaignConflict=c.find(item=>item.current_failure?.kind==='output_conflict')
   const standaloneConflict=e.experiments.map(experiment=>{
    const task=(experiment.tasks||[]).find(candidate=>candidate.output_conflict)
    return task?{experiment,task}:null
   }).find(Boolean)
   if(campaignConflict?.current_failure){
    const failure=campaignConflict.current_failure
    setOutputConflict({scope:'campaign',campaign_id:campaignConflict.campaign_id,experiment_id:failure.experiment_id,experiment_name:failure.experiment_name||failure.source_experiment_id||failure.experiment_id,task_id:failure.task_id,task_name:failure.task_name,destination:failure.destination||'',error:failure.error||'The output directory already exists.'})
   }else if(standaloneConflict){
    setOutputConflict({scope:'standalone',experiment_id:standaloneConflict.experiment.experiment_id,experiment_name:standaloneConflict.experiment.name,task_id:standaloneConflict.task.task_id,task_name:standaloneConflict.task.name,destination:standaloneConflict.task.destination||'',error:standaloneConflict.task.error||'The output directory already exists.'})
   }else{
    setOutputConflict(null)
   }
  }catch(err){setError(err instanceof Error?err.message:'Could not refresh AUTOMATE SDL data.')}
  finally{setLoading(false);refreshInFlight.current=false}
 },[experimentOffset])

 const loadCampaignPage=useCallback(async(id:string,offset:number)=>{
  if(!id){setCampaignPage(null);return}
  try{setCampaignPage(await api.campaignExperiments(id,offset,PAGE_SIZE))}
  catch(err){setNotice(err instanceof Error?err.message:'Could not load campaign experiments.')}
 },[])

 const loadCampaignFolders=useCallback(async()=>{
  setCampaignFoldersLoading(true)
  setCampaignFoldersError('')
  try{
   const folders=await api.campaignFolders()
   setCampaignFolders(folders)
   setCampaignIdInput(current=>current&&folders.some(folder=>folder.folder_name===current)?current:(folders[0]?.folder_name||''))
  }catch(err){
   setCampaignFoldersError(err instanceof Error?err.message:'Could not load campaign folders.')
  }finally{
   setCampaignFoldersLoading(false)
  }
 },[])

 useEffect(()=>{void load();const timer=window.setInterval(()=>void load(),5000);return()=>window.clearInterval(timer)},[load])
 useEffect(()=>{setMobile(false)},[loc.pathname])
 useEffect(()=>{if(selectedCampaign)void loadCampaignPage(selectedCampaign,campaignOffset)},[selectedCampaign,campaignOffset,loadCampaignPage,campaigns])
 useEffect(()=>{if(loc.pathname==='/campaigns')void loadCampaignFolders()},[loc.pathname,loadCampaignFolders])

 const title=nav.find(item=>item[0]===loc.pathname)?.[1]??'Dashboard'
 const onlineInstruments=instruments.filter(item=>instrumentState(item)==='online').length
 const instrumentErrors=instruments.filter(item=>instrumentState(item)==='error').length
 const activeCampaigns=campaigns.filter(c=>['running','paused','needs_attention'].includes(normalized(c.status)))
 const failedCampaigns=campaigns.filter(c=>normalized(c.status)==='needs_attention')

 async function runCampaignAction(id:string,action:string){
  const retryMatch=action.match(/^retry:(.+)$/)
  const skipMatch=action.match(/^skip:(.+)$/)
  const label=retryMatch?'retry':skipMatch?'skip':action
  if(label==='stop'&&!window.confirm('Stop this campaign? Progress and task history will be preserved. Tasks already issued to stations may continue.'))return
  setBusyAction(id+':'+label);setNotice('')
  try{
   let restartStatus:string|undefined
   if(retryMatch)await api.campaignRetry(id,retryMatch[1])
   else if(skipMatch)await api.campaignSkip(id,skipMatch[1])
   else if(action==='start')await api.campaignStart(id)
   else if(action==='pause')await api.campaignPause(id)
   else if(action==='resume')await api.campaignResume(id)
   else if(action==='stop')await api.campaignStop(id)
   else if(action==='restart')restartStatus=(await api.campaignRestart(id)).status
   const message=retryMatch?'Retry requested. A new task attempt will be created.':
    skipMatch?'Experiment skipped; campaign will continue.':
    action==='restart'?(restartStatus==='running'?'Campaign restarted from its saved progress.':'Campaign reopened, but an unresolved task needs operator attention before it can resume.'):
    'Campaign '+id+': '+action+' command accepted.'
   setNotice(message)
   await load()
   if(selectedCampaign===id)await loadCampaignPage(id,campaignOffset)
  }catch(err){setNotice(err instanceof Error?err.message:'Campaign action failed.')}
  finally{setBusyAction('')}
 }

 async function importCampaign(){
  const id=campaignIdInput.trim()
  if(!id){setNotice('Select a Campaign Manager campaign folder.');return}
  setBusyAction('campaign-import');setNotice('')
  try{
   const campaign=await api.importCampaign(id,outputPolicy)
   setCampaignIdInput('');setNotice('Imported '+campaign.name+' (run '+(campaign.run_number||1)+') with '+campaign.counts.total+' experiments. '+(outputPolicy==='new_folder'?'A new data folder will be used.':campaign.run_number&&campaign.run_number>1?'Previous experiment folders were backed up and their paths will be reused.':'No previous run existed; the selected data policy uses the new run folder.'))
   setSelectedCampaign(campaign.campaign_id);setCampaignOffset(0);await load();await loadCampaignFolders()
  }catch(err){setNotice(err instanceof Error?err.message:'Campaign import failed.')}
  finally{setBusyAction('')}
 }

 async function standaloneControl(id:string,action:'start'|'pause'|'resume'|'stop'|'reopen'){
  if(action==='stop'&&!window.confirm('Stop this experiment? Its progress and task history will be preserved. Already-issued station tasks may continue.'))return
  setBusyAction(id+':'+action);setNotice('')
  try{
   await api[action](id)
   setNotice(action==='reopen'?'Experiment reopened in a paused state. Press Resume to continue.':'Experiment '+id+': '+action+' accepted.')
   await load()
  }catch(err){setNotice(err instanceof Error?err.message:'Experiment action failed.')}
  finally{setBusyAction('')}
 }

 async function changePassword(){
  const current=window.prompt('Enter your current password:')
  if(current===null)return
  const next=window.prompt('Choose a new password (at least 12 characters):')
  if(next===null)return
  const confirmation=window.prompt('Re-enter the new password:')
  if(confirmation===null)return
  if(next!==confirmation){setNotice('The new passwords do not match.');return}
  setBusyAction('change-password');setNotice('')
  try{await api.changePassword(current,next);setNotice('Password changed successfully.')}
  catch(err){setNotice(err instanceof Error?err.message:'Could not change password.')}
  finally{setBusyAction('')}
 }

 async function markTaskFailed(taskId:string){
  const checked=window.confirm('Before continuing, physically inspect the instrument and confirm that it is no longer executing this task. The action is unsafe while the instrument may still be running. Have you completed that check?')
  if(!checked)return
  const note=window.prompt('Record what you inspected and why this task is being marked failed:')
  if(!note?.trim())return
  setBusyAction(taskId+':mark-failed');setNotice('')
  try{await api.markTaskFailed(taskId,note.trim());setNotice('Task marked failed and its reservation released. Review the instrument before retrying.');await load()}
  catch(err){setNotice(err instanceof Error?err.message:'Could not mark the task failed.')}
  finally{setBusyAction('')}
 }

 async function standaloneRetry(id:string){
  setBusyAction(id+':retry');setNotice('')
  try{await api.retry(id);setNotice('Retry requested. A new task attempt will be created.');await load()}
  catch(err){setNotice(err instanceof Error?err.message:'Experiment retry failed.')}
  finally{setBusyAction('')}
 }

 async function reopenCampaignExperiment(campaignId:string,experimentId:string){
  setBusyAction(campaignId+':reopen:'+experimentId);setNotice('')
  try{
   await api.campaignReopenExperiment(campaignId,experimentId)
   setNotice('Experiment reopened. It will continue from its saved step.')
   await load()
   if(selectedCampaign===campaignId)await loadCampaignPage(campaignId,campaignOffset)
  }catch(err){setNotice(err instanceof Error?err.message:'Could not reopen campaign experiment.')}
  finally{setBusyAction('')}
 }

 async function resolveOutputConflict(decision:'replace'|'stop'){
  if(!outputConflict)return
  const conflict=outputConflict
  setBusyAction('output-conflict:'+conflict.experiment_id);setNotice('')
  try{
   if(conflict.scope==='campaign'&&conflict.campaign_id){
    await api.campaignOutputConflict(conflict.campaign_id,conflict.experiment_id,decision)
   }else{
    await api.experimentOutputConflict(conflict.experiment_id,decision)
   }
   setOutputConflict(null)
   setNotice(decision==='replace'?'Previous output moved to a backup folder. The task is queued for dispatch to the station.':'Experiment stopped without overwriting its existing output.')
   await load()
   if(conflict.campaign_id&&selectedCampaign===conflict.campaign_id)await loadCampaignPage(conflict.campaign_id,campaignOffset)
  }catch(err){setNotice(err instanceof Error?err.message:'Could not resolve output conflict.')}
  finally{setBusyAction('')}
 }

 async function standaloneImport(){
  if(!yamlFile)return
  setBusyAction('standalone-import');setNotice('')
  try{await api.importExperiment(await yamlFile.text());setYamlFile(null);setNotice('Standalone experiment imported.');await load()}
  catch(err){setNotice(err instanceof Error?err.message:'Experiment import failed.')}
  finally{setBusyAction('')}
 }

 async function demoTaskAction(taskId:string,action:'confirm'|'complete'){
  setBusyAction(taskId+':'+action);setNotice('')
  try{if(action==='confirm')await api.confirmDemoTask(taskId);else await api.completeDemoTask(taskId);setNotice(action==='confirm'?'Demo station confirmed sample loading.':'Demo station reported task completion.');await load()}
  catch(err){setNotice(err instanceof Error?err.message:'Demo action failed.')}
  finally{setBusyAction('')}
 }
 async function createDemo(){
  setBusyAction('demo');setNotice('')
  try{const result=await api.setupDemo();setNotice(result.message+' Experiment: '+result.experiment_id);await load()}
  catch(err){setNotice(err instanceof Error?err.message:'Demo setup failed.')}
  finally{setBusyAction('')}
 }

 async function createParallelDemoCampaign(){
  setBusyAction('parallel-demo-campaign');setNotice('')
  try{
   const result=await api.setupParallelDemoCampaign()
   setSelectedCampaign(result.campaign_id);setCampaignOffset(0)
   setNotice(result.message+' Campaign: '+result.campaign_id+'. Two instruments can receive tasks in parallel; experiment 3 waits for instrument A.')
   await load()
  }catch(err){setNotice(err instanceof Error?err.message:'Parallel demo campaign setup failed.')}
  finally{setBusyAction('')}
 }

 const campaignActionHandler=(id:string,action:'start'|'pause'|'resume'|'stop'|'restart')=>void runCampaignAction(id,action)
 const selectCampaign=(id:string)=>{setSelectedCampaign(id);setCampaignOffset(0);window.scrollTo({top:0,behavior:'smooth'})}
 const selected=campaigns.find(c=>c.campaign_id===selectedCampaign)
 const allCampaignExperiments=campaignPage?.experiments||[]

 return <div className="shell">
  <aside className={'sidebar '+(mobile?'open':'')}>
   <div className="brand"><div className="mark"><Activity/></div><div><b>AUTOMATE SDL</b><small>Laboratory automation</small></div></div>
   <label>WORKSPACE</label>
   <nav>{nav.map(([to,name,Icon])=><NavLink key={to} to={to} end={to==='/'} className={({isActive})=>isActive?'active':''}><Icon size={17}/>{name}</NavLink>)}</nav>
   <div className="sidefoot">● <span>Platform online</span><small>v0.5.0</small></div>
  </aside>
  <main>
   <header><button className="mobile" onClick={()=>setMobile(!mobile)}><Menu/></button><div><small>AUTOMATE SDL / Laboratory workspace</small><h1>{title}</h1></div><div className="topright"><span className="api-dot">● {error?'API unavailable':loading?'Connecting':'API connected'}</span><button onClick={()=>void load()} title="Refresh"><RefreshCw size={17}/></button><button className="signout-button" disabled={busyAction==='change-password'} onClick={()=>void changePassword()}>Change password</button><button className="signout-button" onClick={onLogout}>Sign out</button><b className="avatar">{user.username}</b></div></header>
   <section className="content">
    {loading?<div className="loading">Connecting to AUTOMATE SDL…</div>:<>
     {error&&<div className="error refresh-error"><AlertCircle/><div><b>Could not refresh live data</b><p>{error}</p></div><button onClick={()=>void load()}>Retry</button></div>}
     {notice&&<div className="notice action-notice"><AlertCircle/><div>{notice}</div></div>}
     {outputConflict&&<div className="output-conflict-backdrop" role="presentation">
      <section className="output-conflict-dialog" role="alertdialog" aria-modal="true" aria-labelledby="output-conflict-title">
       <div className="failure-heading"><AlertCircle size={18}/><b>Existing experiment output detected</b></div>
       <h2 id="output-conflict-title">{outputConflict.experiment_name}</h2>
       <p>The next task, <b>{outputConflict.task_name}</b>, needs to write to an output folder that already exists.</p>
       <code>{outputConflict.destination}</code>
       <p className="output-conflict-help">Replace moves the existing folder to a backup beside it, then issues the task using the same destination. The previous files are preserved. Stop leaves the existing output untouched and does not issue this task.</p>
       <div className="failure-actions">
        <button className="action primary" disabled={busyAction.startsWith('output-conflict:')} onClick={()=>void resolveOutputConflict('replace')}>Replace existing output and continue</button>
        <button className="action danger" disabled={busyAction.startsWith('output-conflict:')} onClick={()=>void resolveOutputConflict('stop')}>Stop this experiment</button>
       </div>
      </section>
     </div>}
     <Routes>
      <Route path="/" element={<>
       <PageHeading title="Laboratory overview" description="Campaign status, execution progress, and instrument health." aside={<small>Updated {updated?.toLocaleTimeString()||'—'}</small>}/>
       <div className="instrument-summary">
        <Stat icon={<FlaskConical/>} label="Campaigns" value={campaigns.length} hint="Imported campaigns"/>
        <Stat icon={<Activity/>} label="Campaigns in progress" value={campaigns.filter(c=>['running','paused'].includes(normalized(c.status))).length} hint="Running or paused"/>
        <Stat icon={<AlertCircle/>} label="Campaigns needing attention" value={failedCampaigns.length} hint="Operator decision required"/>
       </div>
       {failedCampaigns.length>0&&<div className="dashboard-section-heading"><div><h2>Requires attention</h2><p>Campaigns pause when a workflow needs an operator decision.</p></div></div>}
       <div className="dashboard-experiment-stack">
        {failedCampaigns.map(c=><CampaignSummaryCard key={c.campaign_id} campaign={c} busy={busyAction.startsWith(c.campaign_id)} onAction={runCampaignAction} onSelect={selectCampaign} showExperimentDetails={false} showWorkflow={true}/>)}
       </div>
       <div className="dashboard-section-heading"><div><h2>Ongoing campaigns</h2><p>Live progress through each campaign's ordered workflow.</p></div><Link to="/campaigns">All campaigns →</Link></div>
       <div className="dashboard-experiment-stack">
        {activeCampaigns.filter(c=>normalized(c.status)!=='needs_attention').map(c=><CampaignSummaryCard key={c.campaign_id} campaign={c} busy={busyAction.startsWith(c.campaign_id)} onAction={runCampaignAction} onSelect={selectCampaign} showExperimentDetails={false} showWorkflow={true}/>)}
        {activeCampaigns.length===0&&<section className="panel ongoing-placeholder"><FlaskConical size={25}/><b>No ongoing campaigns</b><span>Import a Campaign Manager campaign and start its workflow.</span><Link to="/campaigns">Open Campaigns →</Link></section>}
       </div>
       <div className="dashboard-section-heading"><div><h2>Instrument health</h2><p>Current station and instrument heartbeat reports.</p></div><Link to="/instruments">View instruments →</Link></div>
       <div className="instrument-summary">
        <Stat icon={<Boxes/>} label="Registered instruments" value={instruments.length} hint="Total registered"/>
        <Stat icon={<CheckCircle2/>} label="Online instruments" value={onlineInstruments} hint="Healthy heartbeat"/>
        <Stat icon={<AlertCircle/>} label="Instrument errors" value={instrumentErrors} hint="Fault or error status"/>
       </div>
      </>}/>
      <Route path="/campaigns" element={<>
       <PageHeading title="Campaign manager" description="Import a complete Campaign Manager output folder and execute its experiments sequentially." aside={<Pill value={campaigns.length+' campaigns'}/>}/>
       <section className="panel import-panel">
        <h3><Upload size={15}/> Import / re-import Campaign Manager campaign</h3>
        <p>Choose any campaign folder, including campaigns imported previously. Each import creates a separate execution record.</p>
        {campaignFoldersError&&<p className="control-hint">{campaignFoldersError}</p>}
        <div className="import-controls">
         <label className="control-hint" htmlFor="campaign-folder-select">Campaign folder (descriptive name)</label>
         <select id="campaign-folder-select" className="text-input" value={campaignIdInput} disabled={campaignFoldersLoading||campaignFolders.length===0} onChange={e=>setCampaignIdInput(e.target.value)}>
          <option value="">{campaignFoldersLoading?'Loading campaign folders…':'Select a campaign folder'}</option>
          {campaignFolders.map(folder=><option key={folder.folder_name} value={folder.folder_name}>{folder.campaign_name} · {folder.folder_name} [{folder.campaign_id}]{folder.is_imported?' · previously imported ('+folder.imported_runs+' runs)':''}</option>)}
         </select>
         <label className="control-hint" htmlFor="campaign-output-policy">Experimental data handling</label>
         <select id="campaign-output-policy" className="text-input" value={outputPolicy} onChange={e=>setOutputPolicy(e.target.value as 'new_folder'|'replace_existing')}>
          <option value="new_folder">Create a new data folder — keep previous results</option>
          <option value="replace_existing">Reuse latest data folder — back up previous results first</option>
         </select>
         <button className="action" type="button" title="Refresh campaign folders" disabled={campaignFoldersLoading} onClick={()=>void loadCampaignFolders()}><RefreshCw size={14}/> Refresh folders</button>
         <button className="action primary" disabled={!campaignFolders.some(folder=>folder.folder_name===campaignIdInput)||busyAction==='campaign-import'} onClick={()=>void importCampaign()}><Upload size={14}/>{busyAction==='campaign-import'?'Importing…':'Import / re-import'}</button>
        </div>
        {!campaignFoldersLoading&&!campaignFoldersError&&!campaignFolders.length&&<small>No eligible campaign folders found under the configured campaigns_root.</small>}
        <small>When reusing data, the previous run's experiment folders are moved to timestamp/run-specific backup folders. Replacement is blocked while older station tasks are active.</small>
        <div className="demo-controls">
         <div><b>Test parallel scheduling without laboratory hardware</b><small>Creates three simulated experiments sharing two virtual instruments. The first two should start together; the third waits for instrument A.</small></div>
         <button className="action primary" disabled={!!busyAction} onClick={()=>void createParallelDemoCampaign()}><Cpu size={14}/>{busyAction==='parallel-demo-campaign'?'Creating…':'Create parallel demo campaign'}</button>
        </div>
        <small>After creating it, press Start campaign. Open Experiments to use Confirm sample loaded and Simulate completion on the DEMO-PC tasks. Completing either first task should release its instrument to the waiting experiment.</small>
       </section>
       {selected&&<section className="panel selected-campaign">
        <div className="campaign-card-head"><div><small>Selected campaign</small><h3>{selected.name}</h3><small>{selected.source_campaign_id||selected.campaign_id} · Run {selected.run_number||1} · {selected.campaign_id}</small></div><Pill value={niceStatus(selected.status)}/></div>
        <div className="campaign-stats">
         <div><b>{selected.counts.total}</b><small>Total</small></div><div><b>{selected.counts.completed}</b><small>Completed</small></div><div><b>{selected.counts.running}</b><small>Running</small></div><div><b>{selected.counts.remaining}</b><small>Remaining</small></div>
        </div>
        <CampaignControls campaign={selected} busy={busyAction.startsWith(selected.campaign_id)} onAction={campaignActionHandler}/>
        {selected.current_failure&&<div className="failure-panel">
         <div className="failure-heading"><AlertCircle size={17}/><b>Experiment failed — operator decision required</b></div>
         <b>{selected.current_failure.experiment_name||selected.current_failure.source_experiment_id||selected.current_failure.experiment_id} · {selected.current_failure.task_name}</b>
         <small>{selected.current_failure.task_id} · {selected.current_failure.status}</small>
         <p>{selected.current_failure.error||'The station reported a failure without an error description.'}</p>
         {selected.current_failure.kind!=='output_conflict'&&<div className="failure-actions">
          <button className="action primary" disabled={!!busyAction} onClick={()=>void runCampaignAction(selected.campaign_id,'retry:'+selected.current_failure!.experiment_id)}><RotateCcw size={13}/> Retry experiment</button>
          <button className="action" disabled={!!busyAction} onClick={()=>void runCampaignAction(selected.campaign_id,'skip:'+selected.current_failure!.experiment_id)}><SkipForward size={13}/> Skip experiment</button>
          <button className="action danger" disabled={!!busyAction} onClick={()=>void runCampaignAction(selected.campaign_id,'stop')}>Stop campaign</button>
         </div>}
        </div>}
        {selected.current_experiment_detail&&<div className="current-workflow">
         <h3>Current experiment · {selected.current_experiment_detail.name||selected.current_experiment_detail.source_experiment_id||selected.current_experiment_detail.experiment_id}</h3>
         <WorkflowDiagram tasks={selected.current_experiment_detail.tasks||[]} plannedSteps={selected.current_experiment_detail.planned_steps||[]}/>
         <TaskRows tasks={selected.current_experiment_detail.tasks||[]}/>
        </div>}
        {(selected.upcoming_experiments||[]).length>0&&<div className="upcoming-list selected-upcoming">
         <b>Upcoming experiments</b>
         {(selected.upcoming_experiments||[]).map(item=><div className="upcoming-row" key={item.experiment_id}>
          <span>{item.name||item.source_experiment_id||item.experiment_id}</span><small>{item.source_experiment_id||item.experiment_id} · Experiment {item.campaign_order} · {niceStatus(item.status)}</small>
         </div>)}
        </div>}
        <div className="dashboard-section-heading"><div><h3>Campaign experiments</h3><p>Manifest order · page size 10.</p></div></div>
        <div className="campaign-experiment-list">{allCampaignExperiments.map(item=><div className="campaign-experiment-row" key={item.experiment_id}>
         <div><b>{item.name||item.source_experiment_id||item.experiment_id}</b><small>{item.source_experiment_id||item.experiment_id} · Experiment {item.campaign_order}</small></div>
         <Pill value={niceStatus(item.status)}/>
         {['stopped','aborted'].includes(normalized(item.status))&&<button className="action" disabled={!!busyAction||normalized(selected.status)==='stopped'} onClick={()=>void reopenCampaignExperiment(selected.campaign_id,item.experiment_id)}>Reopen</button>}
        </div>)}</div>
        {campaignPage&&<Pagination offset={campaignPage.offset} limit={campaignPage.limit} total={campaignPage.total} onChange={setCampaignOffset}/>}
       </section>}
       <div className="dashboard-section-heading"><div><h2>Imported campaigns</h2><p>Select a campaign to inspect its queue and controls.</p></div></div>
       <div className="dashboard-experiment-stack">
        {campaigns.map(c=><CampaignSummaryCard key={c.campaign_id} campaign={c} busy={busyAction.startsWith(c.campaign_id)} onAction={runCampaignAction} onSelect={selectCampaign} showWorkflow={false}/>)}
        {!campaigns.length&&<section className="panel"><Empty>No campaigns imported yet.</Empty></section>}
       </div>
      </>}/>
      <Route path="/experiments" element={<>
       <PageHeading title="Experiments" description="Inspect individual experiment workflows. Campaign-managed experiments are controlled from Campaigns." aside={<Pill value={experimentTotal.toLocaleString()+' total'}/>}/>
       <section className="panel import-panel">
        <h3><Upload size={15}/> Import standalone experiment</h3>
        <p>Use this only for a single experiment outside a Campaign Manager campaign.</p>
        <div className="import-controls"><input type="file" accept=".yaml,.yml,text/yaml" onChange={e=>setYamlFile(e.target.files?.[0]||null)}/><button className="action primary" disabled={!yamlFile||busyAction==='standalone-import'} onClick={()=>void standaloneImport()}><Upload size={14}/>{busyAction==='standalone-import'?'Importing…':'Import experiment'}</button></div>
        {yamlFile&&<small>Selected: {yamlFile.name}</small>}
        <div className="demo-controls"><div><b>Test without laboratory hardware</b><small>Creates a software-only demo station and two-step experiment.</small></div><button className="action" disabled={!!busyAction} onClick={()=>void createDemo()}><Cpu size={14}/> Create demo experiment</button></div>
       </section>
       <div className="experiment-stack">{experiments.map(e=><ExperimentCard key={e.experiment_id} experiment={e} actionBusy={busyAction} onStandaloneControl={standaloneControl} onStandaloneRetry={standaloneRetry} onDemoTaskAction={demoTaskAction}/>)}
        {!experiments.length&&<section className="panel"><Empty>No experiments in this page.</Empty></section>}
       </div>
       <Pagination offset={experimentOffset} limit={PAGE_SIZE} total={experimentTotal} onChange={setExperimentOffset}/>
      </>}/>
      <Route path="/machines" element={<>
       <PageHeading title="Machines" description="Machine computer heartbeat and registration." aside={<Pill value={machines.length+' machines'}/>}/>
       <section className="panel"><table><thead><tr><th>Machine</th><th>Machine ID</th><th>Description / location</th><th>Status</th><th>Last heartbeat</th></tr></thead><tbody>{machines.map(m=><tr key={m.id}><td><b>{m.name}</b></td><td>{m.machine_id}</td><td>{m.location||m.description||'—'}</td><td><Pill value={m.is_online?'Online':m.is_online===false?'Offline':niceStatus(m.status)}/></td><td>{heartbeat(m.last_heartbeat)}</td></tr>)}</tbody></table></section>
      </>}/>
      <Route path="/instruments" element={<>
       <PageHeading title="Instruments" description="Instrument heartbeat is independent of the host PC." aside={<Pill value={instruments.length+' instruments'}/>}/>
       <section className="panel"><table><thead><tr><th>Instrument</th><th>Type</th><th>Machine</th><th>Status</th><th>Health detail</th><th>Last heartbeat</th></tr></thead><tbody>{instruments.map(i=><tr key={i.id}><td><b>{i.name}</b><small>{i.instrument_id}</small></td><td>{i.instrument_type||i.type||'—'}</td><td>{i.machine?.name||i.machine_name||'—'}</td><td><Pill value={niceStatus(instrumentState(i))}/></td><td className="instrument-health-detail">{i.heartbeat_message||'—'}</td><td>{heartbeat(i.last_heartbeat)}</td></tr>)}</tbody></table></section>
      </>}/>
      <Route path="/tasks" element={<>
       <PageHeading title="Tasks & queue" description="Individual instrument operations and their station-reported status." aside={<Pill value={tasks.length+' tasks'}/>}/>
       <section className="panel"><table><thead><tr><th>Task</th><th>Experiment</th><th>Station</th><th>Operation</th><th>Status</th><th>Created</th><th>Recovery</th></tr></thead><tbody>{tasks.map(t=><tr key={t.task_id}><td><b>{t.task_id}</b><small>{t.name}</small></td><td>{t.experiment_id||'—'}</td><td>{t.machine_id||'—'}<small>{t.instrument_id||'Instrument unknown'}</small></td><td>{t.operation||'—'}</td><td><Pill value={niceStatus(t.status)}/></td><td>{heartbeat(t.created_at)}</td><td>{['pending','waiting_for_operator','running'].includes(normalized(t.status))?<button className="action danger" disabled={busyAction===t.task_id+':mark-failed'} onClick={()=>void markTaskFailed(t.task_id)}>{busyAction===t.task_id+':mark-failed'?'Updating…':'Mark failed'}</button>:'—'}</td></tr>)}</tbody></table>{!tasks.length&&<Empty>No tasks have been issued.</Empty>}</section>
      </>}/>
      <Route path="/data" element={<DataPage/>}/>
      <Route path="/settings" element={<SettingsPage/>}/>
      <Route path="*" element={<div className="panel placeholder"><Settings/><h2>{title}</h2><p>This section is not connected in this release.</p></div>}/>
     </Routes>
    </>}
   </section>
   <footer>AUTOMATE SDL · Campaign-level orchestration · Independent station agents · Shared-folder communication</footer>
  </main>
 </div>
}


function LoginPage({onLogin,setupRequired}:{onLogin:(user:SessionUser)=>void;setupRequired:boolean}){
 const [username,setUsername]=useState('SDL')
 const [password,setPassword]=useState('')
 const [passwordConfirmation,setPasswordConfirmation]=useState('')
 const [busy,setBusy]=useState(false)
 const [error,setError]=useState('')

 async function submit(event:FormEvent<HTMLFormElement>){
  event.preventDefault()
  setBusy(true)
  setError('')
  try{
   if(setupRequired && password!==passwordConfirmation){setError('The passwords do not match.');return}
   const result=setupRequired
    ?await api.setup(username.trim(),password,username.trim())
    :await api.login(username.trim(),password)
   onLogin(result.user)
  }catch(err){
   setError(err instanceof Error?err.message:'Login failed.')
  }finally{
   setBusy(false)
  }
 }

 return <main className="auth-shell">
  <form className="auth-card" onSubmit={submit}>
   <div className="auth-brand-mark"><Activity size={22}/></div>
   <p className="auth-eyebrow">LABORATORY AUTOMATION</p>
   <h1>AUTOMATE SDL</h1>
   <p className="auth-description">{setupRequired?'Create the first local operator account. Use a unique password of at least 12 characters.':'Sign in to the local Control Center.'}</p>
   <label htmlFor="sdl-user-id">User ID</label>
   <input id="sdl-user-id" autoComplete="username" value={username} onChange={event=>setUsername(event.target.value)} required/>
   <label htmlFor="sdl-password">Password</label>
   <input id="sdl-password" type="password" autoComplete={setupRequired?'new-password':'current-password'} minLength={setupRequired?12:1} value={password} onChange={event=>setPassword(event.target.value)} required/>
   {setupRequired&&<><label htmlFor="sdl-password-confirm">Confirm password</label><input id="sdl-password-confirm" type="password" autoComplete="new-password" minLength={12} value={passwordConfirmation} onChange={event=>setPasswordConfirmation(event.target.value)} required/></>}
   {error&&<div className="auth-error" role="alert">{error}</div>}
   <button className="auth-submit" type="submit" disabled={busy||!username.trim()||!password||(setupRequired&&password!==passwordConfirmation)}>{busy?(setupRequired?'Creating account…':'Signing in…'):(setupRequired?'Create account':'Sign in')}</button>
   <small>{setupRequired?'Initial setup is available only until the first account is created.':'Local account authentication'}</small>
  </form>
 </main>
}

export default function App(){
 const [user,setUser]=useState<SessionUser|null>(null)
 const [checkingSession,setCheckingSession]=useState(true)
 const [setupRequired,setSetupRequired]=useState(false)

 useEffect(()=>{
  let active=true
  const handleUnauthorized=()=>setUser(null)
  window.addEventListener('sdl:unauthorized',handleUnauthorized)
  Promise.all([
   api.currentUser().catch(()=>null),
   api.setupStatus().catch(()=>({setup_required:false})),
  ]).then(([session,setup])=>{
   if(active){setUser(session?.user||null);setSetupRequired(setup.setup_required)}
  }).finally(()=>{if(active)setCheckingSession(false)})
  return ()=>{active=false;window.removeEventListener('sdl:unauthorized',handleUnauthorized)}
 },[])

 async function signOut(){
  try{await api.logout()}catch{/* Clear local UI state even if the backend is unavailable. */}
  setUser(null)
 }

 if(checkingSession){
  return <div className="auth-shell"><div className="auth-loading">Checking session…</div></div>
 }
 if(!user)return <LoginPage setupRequired={setupRequired} onLogin={user=>{setUser(user);setSetupRequired(false)}}/>
 return <WorkspaceApp user={user} onLogout={()=>void signOut()}/>
}
