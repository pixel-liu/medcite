/* Task operations, account administration, and user-authorized answer review. */
(() => {
  'use strict';
  const $ = s => document.querySelector(s);
  const auth = window.medciteAuth;
  const userSurface = document.body.dataset.surface === 'user';
  const roles = {admin:'管理员',curator:'资料维护者',reviewer:'医学审核员',user:'普通用户'};
  const categories = {incorrect:'内容有误',unclear:'解释不清楚',citation:'引用有疑问',other:'其他问题'};
  const decisions = {supported:'证据支持',needs_correction:'需要修正',insufficient_evidence:'证据不足'};
  const taskLabels = {queued:'等待中',processing:'处理中',completed:'已完成',failed:'失败'};
  const state = {taskPage:1,accountPage:1,feedbackPage:1,reviewPage:1,taskId:null,accountId:null,feedbackTarget:null,review:null};
  const generations = {};
  let poll = null, initialized = false;
  function el(tag,text='',cls='') {const e=document.createElement(tag);e.textContent=text;if(cls)e.className=cls;return e;}
  function button(text, action, cls='btn secondary small') {const e=el('button',text,cls);e.type='button';e.addEventListener('click',action);return e;}
  function badge(text,kind='') {return el('span',text,`p1-badge ${kind}`);}
  function date(raw) {if(!raw)return '未记录';const value=new Date(typeof raw==='number'?raw*1000:raw);return Number.isNaN(value.valueOf())?'未记录':value.toLocaleString('zh-CN',{hour12:false});}
  function error(selector,message='') {const target=$(selector);if(target){target.textContent=message;target.hidden=!message;}}
  async function api(url, options={}) {
    const response=await fetch(url,{...options,cache:'no-store',headers:{...auth.headers(),...(options.body?{'Content-Type':'application/json'}:{}),...options.headers}});
    const payload=response.status===204?{}:await response.json().catch(()=>({}));
    if(!response.ok){if(response.status===401)location.assign(userSurface?'/login':'/login?next=/admin');throw new Error(typeof payload.detail==='string'?payload.detail:'操作未完成，请检查输入后重试。');}
    return payload;
  }
  function query(params) {return new URLSearchParams(Object.entries(params).filter(([,value])=>value!==''&&value!==undefined)).toString();}
  function pager(selector,page,total,size,change) {
    const target=$(selector);if(!target)return;target.replaceChildren();
    const pages=Math.max(1,Math.ceil(total/size));target.append(el('span',`共 ${total} 条 · 第 ${page} / ${pages} 页`));
    for(const [text,next,disabled] of [['上一页',page-1,page<=1],['下一页',page+1,page>=pages]]){const b=button(text,()=>change(next));b.disabled=disabled;target.append(b);}
  }
  function definition(target,items) {const list=el('dl','','p1-definitions');for(const [label,value] of items){const wrap=el('div');wrap.append(el('dt',label),el('dd',value??'未记录'));list.append(wrap);}target.append(list);}
  async function busy(button, work) {if(button.disabled)return;button.disabled=true;try{await work();}finally{button.disabled=false;}}

  async function loadTasks() {
    const current=generations.tasks=(generations.tasks||0)+1;
    error('#tasks-error');clearTimeout(poll);
    try {
      const result=await api('/api/ingestion-jobs?'+query({status:$('#tasks-status').value,q:$('#tasks-query').value.trim(),page:state.taskPage}));
      if(current!==generations.tasks)return;
      const body=$('#tasks-body');body.replaceChildren();
      for(const [status,label] of Object.entries(taskLabels))$(`#task-count-${status}`).textContent=result.counts[status];
      for(const job of result.jobs){
        const row=el('tr'),name=el('td'),status=el('td'),actions=el('td');
        name.append(button(job.filename,()=>selectTask(job.job_id),'p1-title-button'),el('small',job.kind==='rebuild'?'索引重建':job.parent_job_id?'重新上传恢复':'文件解析与索引','p1-meta'));
        status.append(badge(taskLabels[job.status],job.status));
        actions.append(button('查看详情',()=>selectTask(job.job_id)));
        row.append(name,status,el('td',date(job.created_at)),el('td',job.chunk_count??'—'),actions);
        [...row.children].forEach((cell,index)=>cell.dataset.label=['文件','状态','创建时间','片段','操作'][index]);body.append(row);
      }
      $('#tasks-empty').hidden=Boolean(result.jobs.length);
      pager('#tasks-pager',state.taskPage,result.total,20,page=>{state.taskPage=page;loadTasks();});
      document.dispatchEvent(new Event('medcite-tasks-loaded'));
      if(state.taskId)await selectTask(state.taskId);
      if((result.counts.queued||result.counts.processing)&&location.hash==='#tasks'&&!document.hidden)poll=setTimeout(loadTasks,4000);
    } catch(problem){if(current===generations.tasks)error('#tasks-error',problem.message);}
  }
  async function selectTask(id) {
    state.taskId=id;
    try {
      const job=await api('/api/ingestion-jobs/'+encodeURIComponent(id));
      if(state.taskId!==id)return;
      const target=$('#task-detail');target.replaceChildren(el('h2',job.filename),badge(taskLabels[job.status],job.status));
      definition(target,[['任务编号',job.job_id],['创建时间',date(job.created_at)],['最近更新',date(job.updated_at)],['入库片段',job.chunk_count??'—'],['执行次数',`${job.attempts||0} / ${job.max_attempts||1}`],['任务类型',job.kind==='rebuild'?'索引重建':'文件解析与索引'],['发起账号',job.actor_name||job.actor_id||'旧任务未记录']]);
      if(job.parent_job_id){const p=el('p','恢复自原失败任务：','p1-meta');p.append(button(job.parent_job_id,()=>selectTask(job.parent_job_id),'text-link'));target.append(p);}
      if(job.error)target.append(el('p',job.error,'inline-error'));
      if(job.status==='failed'&&job.kind==='rebuild'){target.append(el('p','索引重建失败，原有检索索引继续可用。请处理故障后重新发起。','p1-meta'));if(auth.user.roles.some(role=>['admin','curator'].includes(role)))target.append(button('重新发起索引重建',()=>window.medciteP2?.rebuild(),'btn primary'));}
      if(job.status==='failed'&&job.kind!=='rebuild'){
        target.append(el('p','原上传文件已清理。重新选择修正后的文件，新任务会关联这次失败记录。','p1-meta'));
        if(auth.user.roles.some(role=>['admin','curator'].includes(role)))target.append(button('重新上传恢复',()=>document.dispatchEvent(new CustomEvent('medcite-reupload',{detail:{...job.upload_defaults,retry_of:job.job_id}})),'btn primary'));
      }
      if(job.status==='completed'&&job.document_id)target.append(button('打开入库文档',()=>document.dispatchEvent(new CustomEvent('medcite-open-document',{detail:job.document_id})),'btn primary'));
    }catch(problem){error('#tasks-error',problem.message);}
  }

  async function loadAccounts() {
    const current=generations.accounts=(generations.accounts||0)+1;error('#accounts-error');
    try{
      const result=await api('/api/admin/accounts?'+query({q:$('#accounts-query').value.trim(),role:$('#accounts-role').value,active:$('#accounts-status').value,page:state.accountPage}));
      if(current!==generations.accounts)return;
      const target=$('#accounts-body');target.replaceChildren();
      for(const account of result.accounts){
        const row=el('tr'),name=el('td'),role=el('td'),status=el('td'),actions=el('td'),group=el('div','','p1-actions');actions.append(group);
        name.append(el('strong',account.display_name),el('small',account.username,'p1-meta'));
        account.roles.forEach(value=>role.append(badge(roles[value])));
        status.append(badge(account.active?'启用':'停用',account.active?'completed':'failed'));
        group.append(button('编辑',()=>openAccount(account)),button(account.active?'停用':'启用',event=>busy(event.currentTarget,async()=>{
          if(!confirm(`${account.active?'停用':'启用'}账号“${account.display_name}”？${account.active?'现有登录将撤销。':''}`))return;
          try{await api('/api/admin/accounts/'+account.id,{method:'PATCH',body:JSON.stringify({active:!account.active})});loadAccounts();}catch(problem){error('#accounts-error',problem.message);}
        })),button('重置密码',event=>busy(event.currentTarget,()=>resetLink(account))),button('操作记录',()=>showAccountEvents(account)));
        if(account.id===auth.user.id)group.children[1].disabled=true;
        row.append(name,role,status,el('td',date(account.created_at)),actions);
        [...row.children].forEach((cell,index)=>cell.dataset.label=['账号','角色','状态','创建时间','操作'][index]);target.append(row);
      }
      $('#accounts-empty').hidden=Boolean(result.accounts.length);
      pager('#accounts-pager',state.accountPage,result.total,20,page=>{state.accountPage=page;loadAccounts();});
    }catch(problem){if(current===generations.accounts)error('#accounts-error',problem.message);}
  }
  function openAccount(account=null) {
    state.accountId=account?.id||null;$('#account-edit-form').reset();error('#account-edit-error');
    $('#account-edit-title').textContent=account?'编辑账号':'创建后台账号';
    $('#account-edit-username').value=account?.username||'';$('#account-edit-username').readOnly=Boolean(account);
    $('#account-edit-name').value=account?.display_name||'';
    $('#account-edit-password-field').hidden=Boolean(account);$('#account-edit-password').required=!account;
    document.querySelectorAll('.p1-role').forEach(input=>{input.checked=account?account.roles.includes(input.value):input.value==='curator';});
    $('#account-edit-dialog').showModal();
  }
  async function saveAccount(event) {
    event.preventDefault();await busy($('#account-edit-save'),async()=>{
      error('#account-edit-error');const payload={display_name:$('#account-edit-name').value.trim(),roles:[...document.querySelectorAll('.p1-role:checked')].map(e=>e.value)};
      if(!payload.roles.length){error('#account-edit-error','请至少选择一个角色。');return;}
      if(!state.accountId)Object.assign(payload,{username:$('#account-edit-username').value.trim(),password:$('#account-edit-password').value});
      try{const saved=await api('/api/admin/accounts'+(state.accountId?'/'+state.accountId:''),{method:state.accountId?'PATCH':'POST',body:JSON.stringify(payload)});$('#account-edit-password').value='';$('#account-edit-dialog').close();$('#accounts-query').value=saved.username;$('#accounts-role').value=saved.roles.every(role=>role==='user')?'user':'staff';$('#accounts-status').value='';state.accountPage=1;loadAccounts();}
      catch(problem){error('#account-edit-error',problem.message);}
    });
  }
  async function resetLink(account) {
    try{
      const result=await api(`/api/admin/accounts/${account.id}/password-reset`,{method:'POST'});
      $('#reset-link-title').textContent=`重置“${account.display_name}”的密码`;
      $('#reset-link-value').value=new URL(result.reset_path,location.origin).href;
      $('#reset-link-message').textContent='链接有效期 30 分钟，仅可使用一次。请通过可信渠道交给账号本人；此处关闭后不会再次显示。';
      $('#reset-link-dialog').showModal();
    }catch(problem){error('#accounts-error',problem.message);}
  }
  async function showAccountEvents(account) {
    try{
      const result=await api(`/api/admin/accounts/${account.id}/events`);
      const target=$('#account-events-list');target.replaceChildren();
      const labels={create:'创建账号',update:'更新账号',password_reset_requested:'生成密码重置链接',password_reset_completed:'完成密码重置'};
      for(const event of result.events){const item=el('li');item.append(el('strong',labels[event.action]||event.action),el('small',`${date(event.created_at)} · 操作者 ${event.actor_name||event.actor_id}`,'p1-meta'));if(event.detail.roles)item.append(el('p',`角色：${event.detail.roles.map(role=>roles[role]).join('、')}${Object.hasOwn(event.detail,'active')?` · ${event.detail.active?'启用':'停用'}`:''}`));target.append(item);}
      if(!result.events.length)target.append(el('li','没有操作记录。'));
      $('#account-events-title').textContent=`${account.display_name}的操作记录`;$('#account-events-dialog').showModal();
    }catch(problem){error('#accounts-error',problem.message);}
  }

  function attachFeedback(article,conversationId,messageId) {
    if(!userSurface||!messageId)return;
    article.append(button('反馈 / 申请审核',()=>{
      state.feedbackTarget={conversation_id:conversationId,message_id:messageId};
      $('#feedback-form').reset();error('#feedback-submit-error');$('#feedback-dialog').showModal();
    },'btn ghost small feedback-action'));
  }
  async function sendFeedback(event) {
    event.preventDefault();await busy($('#feedback-submit'),async()=>{
      try{
        await api('/api/feedback',{method:'POST',body:JSON.stringify({...state.feedbackTarget,category:$('#feedback-category').value,notes:$('#feedback-notes').value.trim(),consent:$('#feedback-consent').checked})});
        $('#feedback-dialog').close();location.hash='feedback';loadMyFeedback();
      }catch(problem){error('#feedback-submit-error',problem.message);}
    });
  }
  function snapshot(target,record) {
    const saved=record.snapshot;target.replaceChildren(el('h2',saved.question||'本轮反馈'),badge(record.status==='pending'?'待审核':'已处理',record.status));
    target.append(el('h3','用户反馈'),el('p',`${categories[record.category]}${record.notes?'：'+record.notes:''}`,'p1-prose'),el('h3','提交时的回答'),el('p',saved.answer,'p1-prose'));
    if(saved.claims?.length){target.append(el('h3','回答中的结论'));const list=el('ol','','p1-claims');for(const claim of saved.claims){const item=el('li',claim.text||'未提供结论');for(const evidence of claim.evidence||[])item.append(el('blockquote',`[${evidence.citation_id}] ${evidence.quote||''}`));list.append(item);}target.append(list);}
    target.append(el('h3','当时的引用来源'));
    if(!saved.sources.length)target.append(el('p','这轮回答没有引用来源。','p1-meta'));
    for(const source of saved.sources){const details=el('details','','p1-evidence');details.append(el('summary',`[${source.id}] ${source.title||'未命名来源'}`),el('small',`版本：${source.version||'未标注'} · 来源日期：${source.source_date||'未标注'} · 适用人群：${source.population==='general'?'通用人群':source.population||'未标注'}`,'p1-meta'),el('p',source.text||'','p1-prose'));if(source.source_url){try{const url=new URL(source.source_url);if(['http:','https:'].includes(url.protocol)){const link=el('a','打开原始来源','text-link');link.href=url.href;link.target='_blank';link.rel='noopener noreferrer';details.append(link);}}catch{}}target.append(details);}
    if(record.status==='resolved'){target.append(el('h3',`审核结果：${decisions[record.decision]||record.decision}`),el('p',record.reply,'p1-prose'),el('small',`${record.reviewer_name} · ${date(record.reviewed_at)}`,'p1-meta'));}
  }
  async function loadMyFeedback() {
    if(!auth.user)return;const current=generations.mine=(generations.mine||0)+1;error('#my-feedback-error');
    try{
      const result=await api('/api/feedback?'+query({page:state.feedbackPage}));if(current!==generations.mine)return;
      const list=$('#my-feedback-list');list.replaceChildren();
      for(const record of result.feedback){const row=button('',async()=>{try{const detail=await api('/api/feedback/'+record.id);snapshot($('#my-feedback-detail'),detail);}catch(problem){error('#my-feedback-error',problem.message);}},'p1-queue-row');row.append(el('strong',record.question||'本轮反馈'),badge(record.status==='pending'?'待审核':'已处理',record.status),el('small',`${categories[record.category]} · ${date(record.created_at)}`,'p1-meta'));list.append(row);}
      $('#my-feedback-empty').hidden=Boolean(result.feedback.length);
      pager('#my-feedback-pager',state.feedbackPage,result.total,20,page=>{state.feedbackPage=page;loadMyFeedback();});
    }catch(problem){error('#my-feedback-error',problem.message);}
  }
  async function loadReviewQueue() {
    const current=generations.review=(generations.review||0)+1;error('#review-feedback-error');
    try{
      const result=await api('/api/review-feedback?'+query({status:$('#review-feedback-status').value,page:state.reviewPage}));if(current!==generations.review)return;
      const list=$('#review-feedback-list');list.replaceChildren();
      for(const record of result.feedback){const row=button('',()=>selectReview(record.id),'p1-queue-row');row.append(el('strong',record.question||'本轮反馈'),badge(record.status==='pending'?'待审核':'已处理',record.status),el('small',`${categories[record.category]} · ${date(record.created_at)}`,'p1-meta'));list.append(row);}
      $('#review-feedback-empty').hidden=Boolean(result.feedback.length);
      pager('#review-feedback-pager',state.reviewPage,result.total,20,page=>{state.reviewPage=page;loadReviewQueue();});
    }catch(problem){error('#review-feedback-error',problem.message);}
  }
  async function selectReview(id) {
    state.reviewId=id;$('#review-feedback-form').hidden=true;
    try{
      const record=await api('/api/review-feedback/'+id);if(state.reviewId!==id)return;state.review=record;
      snapshot($('#review-feedback-detail'),record);$('#review-feedback-form').hidden=record.status!=='pending';$('#review-feedback-form').reset();
    }catch(problem){error('#review-feedback-error',problem.message);}
  }
  async function resolveReview(event) {
    event.preventDefault();const selected=state.review;if(!selected)return;await busy($('#review-feedback-save'),async()=>{
      try{
        await api(`/api/review-feedback/${selected.id}/resolve`,{method:'POST',body:JSON.stringify({version:selected.version,decision:$('#review-feedback-decision').value,reply:$('#review-feedback-reply').value.trim()})});
        if(state.reviewId===selected.id)await selectReview(selected.id);loadReviewQueue();
      }catch(problem){error('#review-feedback-error',problem.message);}
    });
  }
  function navigate(route) {
    clearTimeout(poll);
    if(!auth.user)return;
    if(route==='tasks')loadTasks();
    if(route==='access')loadAccounts();
    if(route==='feedback')loadMyFeedback();
    if(route==='feedbackReview')loadReviewQueue();
  }
  function init() {
    if(initialized)return;initialized=true;
    $('#tasks-filter')?.addEventListener('submit',event=>{event.preventDefault();state.taskPage=1;loadTasks();});
    $('#tasks-status')?.addEventListener('change',()=>{state.taskPage=1;loadTasks();});
    $('#tasks-refresh')?.addEventListener('click',loadTasks);
    $('#accounts-filter')?.addEventListener('submit',event=>{event.preventDefault();state.accountPage=1;loadAccounts();});
    for(const selector of ['#accounts-role','#accounts-status'])$(selector)?.addEventListener('change',()=>{state.accountPage=1;loadAccounts();});
    $('#accounts-create')?.addEventListener('click',()=>openAccount());$('#account-edit-form')?.addEventListener('submit',saveAccount);
    $('#feedback-form')?.addEventListener('submit',sendFeedback);$('#my-feedback-refresh')?.addEventListener('click',loadMyFeedback);
    $('#review-feedback-refresh')?.addEventListener('click',loadReviewQueue);$('#review-feedback-status')?.addEventListener('change',()=>{state.reviewPage=1;loadReviewQueue();});
    $('#review-feedback-form')?.addEventListener('submit',resolveReview);
    document.querySelectorAll('[data-p1-close]').forEach(b=>b.addEventListener('click',()=>$('#'+b.dataset.p1Close).close()));
    $('#reset-link-dialog')?.addEventListener('close',()=>{$('#reset-link-value').value='';});
    $('#account-edit-dialog')?.addEventListener('close',()=>{$('#account-edit-password').value='';});
    $('#reset-link-copy')?.addEventListener('click',async()=>{try{await navigator.clipboard.writeText($('#reset-link-value').value);$('#reset-link-message').textContent='链接已复制，请交给账号本人。';}catch{$('#reset-link-value').select();$('#reset-link-message').textContent='请选择并复制链接。';}});
    document.addEventListener('medcite-task-created',event=>{state.taskId=event.detail;state.taskPage=1;$('#tasks-status').value='';$('#tasks-query').value='';loadTasks();});
    document.addEventListener('visibilitychange',()=>{if(!document.hidden&&location.hash==='#tasks')loadTasks();else clearTimeout(poll);});
  }
  window.medciteP1={init,navigate,attachFeedback};
})();
