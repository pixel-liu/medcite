/* Versioned system configuration, durable worker health and failure alerts. */
(() => {
  'use strict';
  const $=s=>document.querySelector(s),auth=window.medciteAuth;
  let initialized=false,saved=null,rebuildKey=null,rebuilding=false,connectionVersion=0;
  const fields=['deepseek_model','model_timeout_seconds','agent_recursion_limit','require_approved_medical_sources','retrieval_top_k','chunk_size','chunk_overlap','worker_concurrency','task_max_attempts'];
  function el(tag,text,cls=''){const e=document.createElement(tag);e.textContent=text;if(cls)e.className=cls;return e;}
  function error(selector,message=''){const target=$(selector);if(target){target.textContent=message;target.hidden=!message;}}
  async function api(url,options={}){
    const response=await fetch(url,{...options,cache:'no-store',headers:{...auth.headers(),...(options.body?{'Content-Type':'application/json'}:{}),...options.headers}});
    const result=response.status===204?{}:await response.json().catch(()=>({}));
    if(!response.ok){if(response.status===401)location.assign('/login?next=/admin');throw new Error(typeof result.detail==='string'?result.detail:Array.isArray(result.detail)?'参数无效，请检查范围及切片重叠长度。':'操作未完成，请刷新后重试。');}
    return result;
  }
  function workerMessage(worker){return worker.online_workers?`${worker.online_workers} 个 worker 在线`:'后台 worker 离线，已接收任务会保留在队列中。';}
  function display(result){
    saved=result;connectionVersion++;
    for(const key of fields){const input=$('#setting-'+key);if(input.type==='checkbox')input.checked=result.values[key];else input.value=result.values[key];}
    $('#settings-revision').textContent=`当前版本 ${result.revision}${result.updated_at?' · '+(result.updated_by_name||result.updated_by)+' · '+new Date(result.updated_at).toLocaleString('zh-CN',{hour12:false}):' · 使用服务端默认配置'}`;
    $('#settings-key-status').textContent=result.model_key_configured?'模型密钥已配置。保存新密钥后立即用于后续请求。':'模型密钥未配置，请在下方填写并保存。';
    $('#setting-model_api_key').value='';
    error('#settings-connection-result');
    $('#settings-worker-status').textContent=workerMessage(result.worker);
    $('#settings-index-status').textContent=result.index.needs_rebuild?`${result.index.stale_documents} 份资料尚未使用当前切片设置。请重建索引；重建完成前继续使用原索引。`:`${result.index.documents} 份资料已使用当前切片设置。`;
    const history=$('#settings-history');history.replaceChildren();
    const labels={model_key:'模型密钥',deepseek_model:'模型',model_timeout_seconds:'模型超时',agent_recursion_limit:'工具执行上限',require_approved_medical_sources:'后台已审核资料限制',retrieval_top_k:'默认召回数量',chunk_size:'切片长度',chunk_overlap:'重叠长度',worker_concurrency:'任务并发',task_max_attempts:'最多尝试次数'};
    for(const event of result.history){const row=el('li','');row.append(el('strong',`版本 ${event.revision}`),el('small',`${event.actor_name||event.actor_id} · ${new Date(event.created_at).toLocaleString('zh-CN',{hour12:false})}`,'p1-meta'));for(const [key,value] of Object.entries(event.changes))row.append(el('p',`${labels[key]||key}：${String(value.before)} → ${String(value.after)}`));history.append(row);}
    if(!result.history.length)history.append(el('li','还没有设置变更记录。'));
  }
  async function loadSettings(){error('#settings-error');try{display(await api('/api/admin/settings'));}catch(problem){error('#settings-error',problem.message);}}
  async function saveSettings(event){
    event.preventDefault();if(!saved)return;const submit=$('#settings-save');if(submit.disabled)return;submit.disabled=true;error('#settings-error');error('#settings-success');
    try{
      const values={};for(const key of fields){const input=$('#setting-'+key);values[key]=input.type==='checkbox'?input.checked:input.type==='number'?Number(input.value):input.value.trim();}
      if(values.chunk_overlap>=values.chunk_size)throw new Error('重叠长度必须小于切片长度。');
      const modelKey=$('#setting-model_api_key').value.trim();
      display(await api('/api/admin/settings',{method:'PUT',body:JSON.stringify({revision:saved.revision,values,...(modelKey?{model_api_key:modelKey}:{})})}));
      error('#settings-success','设置已保存。问答参数用于后续请求；已排队任务按提交时的设置执行。');
    }catch(problem){error('#settings-error',problem.message);}finally{submit.disabled=false;}
  }
  async function testConnection(){
    const button=$('#settings-test-connection');if(button.disabled)return;
    const name=$('#setting-deepseek_model'),timeout=$('#setting-model_timeout_seconds');
    if(!name.reportValidity()||!timeout.reportValidity())return;
    const modelKey=$('#setting-model_api_key').value.trim(),result=$('#settings-connection-result');
    const payload={deepseek_model:name.value.trim(),model_timeout_seconds:Number(timeout.value),...(modelKey?{model_api_key:modelKey}:{})};
    const version=++connectionVersion;
    button.disabled=true;button.textContent='正在测试…';result.className='p1-meta';error('#settings-connection-result','正在连接模型服务，最多等待 30 秒…');
    try{
      const response=await api('/api/admin/settings/test-connection',{method:'POST',body:JSON.stringify(payload)});
      if(version!==connectionVersion)return;
      result.className='p2-success';error('#settings-connection-result',`连接成功 · ${response.model} · ${response.latency_ms} ms。${modelKey?'当前填写的密钥尚未保存，请点击“保存设置”使其生效。':'已配置密钥可用。'}`);
    }catch(problem){if(version!==connectionVersion)return;result.className='inline-error';error('#settings-connection-result',problem.message);}
    finally{button.disabled=false;button.textContent='测试连接';}
  }
  async function rebuild(errorSelector='#tasks-error'){
    if(rebuilding)return;rebuilding=true;rebuildKey||=crypto.randomUUID();
    try{const result=await api('/api/index/rebuild',{method:'POST',headers:{'Idempotency-Key':rebuildKey}});rebuildKey=null;location.hash='tasks';document.dispatchEvent(new CustomEvent('medcite-task-created',{detail:result.job_id}));}
    catch(problem){error(errorSelector,problem.message);}finally{rebuilding=false;}
  }
  async function loadOperations(){
    if(!$('#tasks-worker-status'))return;
    try{
      const result=await api('/api/task-alerts');$('#tasks-worker-status').textContent=workerMessage(result.worker);
      const target=$('#task-alert-list');target.replaceChildren();const open=result.alerts.filter(item=>!item.acknowledged_at);
      $('#task-alert-count').textContent=`${open.length} 条未确认告警`;
      for(const alert of open){const row=el('div','','p2-alert');row.dataset.jobId=alert.job_id;row.append(el('p',alert.message),el('small',new Date(alert.created_at).toLocaleString('zh-CN',{hour12:false}),'p1-meta'));const actions=el('div','','p1-actions');const inspect=el('button','查看任务','btn secondary small');inspect.type='button';inspect.addEventListener('click',()=>document.dispatchEvent(new CustomEvent('medcite-task-created',{detail:alert.job_id})));actions.append(inspect);if(auth.user.roles.some(role=>['admin','curator'].includes(role))){const ack=el('button','确认已知晓','btn secondary small');ack.type='button';ack.addEventListener('click',async()=>{ack.disabled=true;try{await api(`/api/task-alerts/${alert.job_id}/acknowledge`,{method:'POST'});loadOperations();}catch(problem){error('#tasks-error',problem.message);ack.disabled=false;}});actions.append(ack);}row.append(actions);target.append(row);}
      if(!open.length)target.append(el('p','没有未确认的任务失败告警。','p1-meta'));
    }catch(problem){error('#tasks-error',problem.message);}
  }
  function init(){
    if(initialized)return;initialized=true;
    $('#settings-test-connection')?.addEventListener('click',testConnection);
    for(const id of ['model_api_key','deepseek_model','model_timeout_seconds'])$('#setting-'+id)?.addEventListener('input',()=>{connectionVersion++;error('#settings-connection-result');});
    $('#settings-form')?.addEventListener('submit',saveSettings);$('#settings-refresh')?.addEventListener('click',loadSettings);
    $('#settings-reset')?.addEventListener('click',async()=>{if(!saved||!confirm('恢复服务端默认设置？已保存的模型密钥会保留；切片参数变化后需要重建索引。'))return;try{display(await api('/api/admin/settings/reset',{method:'POST',body:JSON.stringify({revision:saved.revision})}));error('#settings-success','已恢复默认设置。');}catch(problem){error('#settings-error',problem.message);}});
    $('#settings-rebuild')?.addEventListener('click',()=>rebuild('#settings-error'));$('#tasks-rebuild')?.addEventListener('click',()=>rebuild());
    if(!auth.user?.roles.some(role=>['admin','curator'].includes(role))&&$('#tasks-rebuild'))$('#tasks-rebuild').hidden=true;
    document.addEventListener('medcite-tasks-loaded',loadOperations);
  }
  function navigate(route){if(route==='settings')loadSettings();}
  window.medciteP2={init,navigate,rebuild};
})();
