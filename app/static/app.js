/* Personal conversations persist on the server. Dynamic API content is rendered as text. */
(() => {
'use strict';
const $=(s,c=document)=>c.querySelector(s), $$=(s,c=document)=>[...c.querySelectorAll(s)];
const userSurface=document.body.dataset.surface==='user', auth=window.medciteAuth;
const canWrite=()=>Boolean(auth.user?.roles.some(role=>['admin','curator'].includes(role)));
const canReview=()=>Boolean(auth.user?.roles.some(role=>['admin','reviewer'].includes(role)));
const conversationKey=()=>`medcite:${auth.user?.id}:${userSurface?'user':'admin'}:conversationId`;
const routes={overview:'工作台概览',documents:'文档中心',upload:'上传资料',chat:'问答预览',evaluations:'检索与回答评估',retrieval:'检索测试',citations:'审核中心',tasks:'索引任务',access:'成员与权限',settings:'系统设置',feedback:'我的反馈',feedbackReview:'用户反馈审核'};
const populations={general:'通用人群',adults:'成人',children_adolescents:'儿童与青少年',children_2_9:'2–9 岁儿童',over_10:'10 岁以上',older_adults:'老年人'};
const state={documents:[],loaded:false,page:1,pageSize:8,mode:'file',files:[],uploading:false,pending:false,messages:[],selectedMessage:null,activeDocument:null,confirmResolve:null,chatController:null,conversationId:null,audit:{tab:'documents',documentId:null,documentRevision:null,conversations:[],conversationId:null,messageId:null,conversation:null,loading:false},evaluations:{reports:[],reportId:null,detail:null,loading:false}};
function node(tag,cls='',text=null){const e=document.createElement(tag);if(cls)e.className=cls;if(text!==null)e.textContent=String(text);return e;}
function button(text,cls,action){const e=node('button',cls,text);e.type='button';if(action)e.addEventListener('click',action);return e;}
function show(e,yes=true){if(e)e.hidden=!yes;}
function setText(s,text){if($(s))$(s).textContent=text;}
function value(s){const raw=$(s)?.value.trim()||'';if(['#upload-population','#edit-population','#chat-population'].includes(s))return Object.entries(populations).find(([,label])=>label===raw)?.[0]||raw;return raw;}
function safeURL(raw){try{const u=new URL(raw);return ['http:','https:'].includes(u.protocol)?u.href:null;}catch{return null;}}
function validateSource(raw){if(raw&&!safeURL(raw))throw new Error('来源链接必须是完整的 http:// 或 https:// 地址。');}
function errorMessage(p,fallback='请求失败，请稍后重试。'){if(typeof p?.detail==='string')return p.detail;if(Array.isArray(p?.detail))return p.detail.map(x=>`${(x.loc||[]).slice(1).join('.')}: ${x.msg||'字段无效'}`).join('；');return fallback;}
async function request(url,options={}){const c=options.signal?null:new AbortController(),t=c?setTimeout(()=>c.abort(),15000):null;try{const r=await fetch(url,{...options,signal:options.signal||c.signal,headers:{...auth.headers(),...(typeof options.body==='string'?{'Content-Type':'application/json'}:{}),...options.headers}}),p=await r.json().catch(()=>({}));if(!r.ok){if(r.status===401)location.assign(userSurface?'/login':'/login?next=/admin');const error=new Error(errorMessage(p,`请求失败（${r.status}）。`));error.status=r.status;throw error;}return p;}catch(e){if(e.name==='AbortError'&&c)throw new Error('请求超时，请确认本地服务正在运行。');if(e instanceof TypeError)throw new Error('无法连接服务，请确认本地服务已启动。');throw e;}finally{if(t)clearTimeout(t);}}
function toast(text,kind='success'){const stack=$('#toast-stack');if(!stack)return;const e=node('div',`toast ${kind}`,text);e.setAttribute('role',kind==='error'?'alert':'status');stack.append(e);setTimeout(()=>e.remove(),kind==='error'?8000:4200);}
function formError(s,text=''){const e=$(s);if(e){e.textContent=text;show(e,Boolean(text));}}
function closeSidebar(){
  const sidebar=$('#app-sidebar');
  const hadFocus=sidebar?.contains(document.activeElement);
  sidebar?.classList.remove('is-open');
  if(sidebar)sidebar.inert=window.matchMedia('(max-width:760px)').matches;
  show($('#sidebar-overlay'),false);
  $('#sidebar-toggle')?.setAttribute('aria-expanded','false');
  if(hadFocus)$('#sidebar-toggle')?.focus({preventScroll:true});
}
function routeAllowed(route){if(userSurface)return ['chat','feedback'].includes(route);if(['access','settings'].includes(route))return auth.user?.roles.includes('admin');if(['citations','feedbackReview'].includes(route))return canReview();if(route==='upload')return canWrite();return true;}
function navigate(){let route=location.hash.slice(1);if(!routes[route]||!routeAllowed(route)){route=userSurface?'chat':'documents';history.replaceState(null,'',`#${route}`);}$$('[data-page]').forEach(e=>show(e,e.dataset.page===route));$$('[data-route]').forEach(e=>{const active=e.dataset.route===route;e.classList.toggle('active',active);if(active)e.setAttribute('aria-current','page');else e.removeAttribute('aria-current');});setText('#breadcrumb-current',routes[route]);closeSidebar();document.title=userSurface?'医疗科普问答 · MedCite':`${routes[route]} · MedCite运营管理`;if(route==='citations')loadAudit();if(route==='evaluations')loadEvaluations();window.medciteP1?.navigate(route);window.medciteP2?.navigate(route);}
function openDialog(id){const e=$(id);if(e&&!e.open)e.showModal();}
function closeDialog(id){const e=$(id);if(e?.open)e.close();}
function confirmAction(title,description,accept='确认删除'){if(state.confirmResolve)state.confirmResolve(false);setText('#confirm-title',title);setText('#confirm-description',description);setText('#confirm-accept',accept);openDialog('#confirm-dialog');return new Promise(resolve=>{state.confirmResolve=resolve;});}
function resolveConfirm(yes){const resolve=state.confirmResolve;state.confirmResolve=null;closeDialog('#confirm-dialog');if(resolve)resolve(yes);}
function chunkCount(text){const n=Array.from((text||'').trim()).length;return n?Math.max(1,Math.ceil((n-100)/500)):0;}
function populationLabel(p){return populations[p]||p||'未标注';}
function documentPayload(doc,changes={}){const d={...doc,...changes};return{id:d.id||null,title:d.title,text:d.text,source_url:d.source_url||'',source_date:d.source_date||'',version:d.version||'',population:d.population||'general',status:d.status||'current',metadata:{...(d.metadata||{}),...(Object.hasOwn(d.metadata||{},'status')?{status:d.status}:{})}};}
function statusBadge(status){return node('span',`status-badge ${status}`,status==='archived'?'已归档':'使用中');}
function filteredDocuments(){const q=value('#doc-search').toLocaleLowerCase(),s=value('#doc-status'),p=value('#doc-population');return state.documents.filter(d=>(!s||s==='all'||d.status===s)&&(!p||p==='all'||d.population===p)&&(!q||[d.title,d.id,d.version,d.population,d.text].some(t=>String(t||'').toLocaleLowerCase().includes(q))));}
function updateStats(){const counts={documents:state.documents.length,current:state.documents.filter(d=>d.status==='current').length,archived:state.documents.filter(d=>d.status==='archived').length,chunks:state.documents.reduce((n,d)=>n+chunkCount(d.text),0)};Object.entries(counts).forEach(([k,n])=>$$(`[data-stat="${k}"]`).forEach(e=>{e.textContent=String(n);}));const recent=$('#recent-documents');if(recent){recent.replaceChildren();state.documents.slice(-4).reverse().forEach(d=>{const e=node('div','recent-document');e.append(button(d.title,'doc-title',()=>previewDocument(d.id)),node('span','doc-subtitle',`${populationLabel(d.population)} · ${d.version||'未标版本'}`),statusBadge(d.status));recent.append(e);});}show($('#overview-empty'),!state.documents.length);}
function updateFilterOptions(){const p=$('#doc-population'),oldP=p?.value;if(p){p.replaceChildren();const all=node('option','','全部人群');all.value='all';p.append(all);[...new Set([...Object.keys(populations),...state.documents.map(d=>d.population)])].filter(Boolean).forEach(k=>{const o=node('option','',populationLabel(k));o.value=k;p.append(o);});if([...p.options].some(o=>o.value===oldP))p.value=oldP;}const s=$('#chat-document'),oldD=s?.value;if(s){s.replaceChildren();const all=node('option','','全部现行资料');all.value='';s.append(all);state.documents.filter(d=>d.status==='current').forEach(d=>{const o=node('option','',d.title);o.value=d.id;s.append(o);});if([...s.options].some(o=>o.value===oldD))s.value=oldD;}updateChatScope();}
function renderDocuments(){const body=$('#doc-table-body');if(!body)return;const docs=filteredDocuments(),pages=Math.max(1,Math.ceil(docs.length/state.pageSize));state.page=Math.min(state.page,pages);body.replaceChildren();docs.slice((state.page-1)*state.pageSize,state.page*state.pageSize).forEach(d=>{const row=node('tr'),title=node('td'),status=node('td'),actions=node('td'),group=node('div','table-actions');title.append(button(d.title,'doc-title',()=>previewDocument(d.id)),node('div','doc-subtitle',d.id));status.append(statusBadge(d.status));group.append(button('预览','btn ghost small',()=>previewDocument(d.id)),button('编辑','btn ghost small',()=>editDocument(d.id)),button(d.status==='archived'?'恢复':'归档','btn ghost small',()=>toggleArchive(d.id)),button('删除','btn ghost small danger',()=>deleteDocument(d.id)));if(!canWrite())[...group.children].slice(1).forEach(e=>e.remove());actions.append(group);row.append(title,node('td','',populationLabel(d.population)),node('td','',d.version||'—'),status,node('td','',d.source_date||'—'),node('td','',chunkCount(d.text)),actions);[...row.children].forEach((cell,index)=>{cell.dataset.label=$$('.documents-table th')[index]?.textContent||'';});body.append(row);});setText('#document-count',`${docs.length} 份资料`);show($('#doc-empty'),state.loaded&&!docs.length);const pagination=$('#docs-pagination');if(pagination){pagination.replaceChildren();if(docs.length>state.pageSize){const prev=button('上一页','btn secondary small',()=>{state.page--;renderDocuments();}),next=button('下一页','btn secondary small',()=>{state.page++;renderDocuments();});prev.disabled=state.page===1;next.disabled=state.page===pages;pagination.append(node('span','doc-subtitle',`第 ${state.page} / ${pages} 页 · 共 ${docs.length} 份`),prev,next);}}}
async function loadDocuments(){show($('#doc-loading'));formError('#doc-error');$('#doc-refresh')?.setAttribute('disabled','');try{const p=await request('/api/documents');if(!Array.isArray(p.documents))throw new Error('服务返回了无法识别的资料列表。');state.documents=p.documents;state.loaded=true;updateFilterOptions();updateStats();renderDocuments();}catch(e){formError('#doc-error',e.message);toast(e.message,'error');}finally{show($('#doc-loading'),false);$('#doc-refresh')?.removeAttribute('disabled');}}
function previewDocument(id){const d=state.documents.find(x=>x.id===id);if(!d)return;state.activeDocument=id;setText('#document-dialog-title',d.title);setText('#document-dialog-text',d.text);const meta=$('#document-dialog-meta');if(meta){meta.replaceChildren();[populationLabel(d.population),`版本：${d.version||'未标注'}`,`来源日期：${d.source_date||'未标注'}`,`文档 ID：${d.id}`,`片段：${chunkCount(d.text)}`].forEach(t=>meta.append(node('span','source-meta',t)));meta.append(statusBadge(d.status));if(d.metadata?.source_kind==='synthetic_project_policy')meta.append(node('span','source-meta','合成项目政策 · 非医学指南'));if(d.metadata?.medical_review)meta.append(node('span','source-meta',`专业审核：${d.metadata.medical_review}`));}const link=$('#document-dialog-source'),url=safeURL(d.source_url);if(link){show(link,Boolean(url));if(url){link.href=url;link.target='_blank';link.rel='noopener noreferrer';link.textContent='打开原始来源 ↗';}else link.removeAttribute('href');}setText('#document-dialog-archive',d.status==='archived'?'恢复使用':'归档资料');openDialog('#document-dialog');}
function editDocument(id){const d=state.documents.find(x=>x.id===id);if(!d)return;closeDialog('#document-dialog');Object.entries({id:'id',title:'title',text:'text',version:'version',population:'population',source:'source_url',date:'source_date',status:'status'}).forEach(([field,key])=>{const e=$(`#edit-${field}`);if(e){if(field==='date')e.type=d[key]&&!/^\d{4}-\d{2}-\d{2}$/.test(d[key])?'text':'date';e.value=field==='population'?populationLabel(d[key]):d[key]||(field==='status'?'current':'');}});formError('#edit-error');openDialog('#edit-dialog');}
async function saveDocument(event){event.preventDefault();const original=state.documents.find(d=>d.id===value('#edit-id'));if(!original)return;formError('#edit-error');const submit=$('#edit-submit');submit.disabled=true;submit.textContent='保存中…';try{validateSource(value('#edit-source'));const p=documentPayload(original,{title:value('#edit-title'),text:value('#edit-text'),version:value('#edit-version'),population:value('#edit-population')||'general',source_url:value('#edit-source'),source_date:value('#edit-date'),status:value('#edit-status')});if(!p.title||!p.text)throw new Error('请填写资料标题和正文。');await request('/api/documents',{method:'POST',body:JSON.stringify(p)});closeDialog('#edit-dialog');toast('资料已更新，后续检索使用更新后的正文。');await loadDocuments();}catch(e){formError('#edit-error',e.message);}finally{submit.disabled=false;submit.textContent='保存更改';}}
async function toggleArchive(id){const d=state.documents.find(x=>x.id===id);if(!d)return;const status=d.status==='archived'?'current':'archived';try{await request('/api/documents',{method:'POST',body:JSON.stringify(documentPayload(d,{status}))});closeDialog('#document-dialog');toast(status==='archived'?'资料已归档，不再参与默认问答检索。':'资料已恢复，重新参与默认问答检索。');await loadDocuments();}catch(e){toast(e.message,'error');}}
async function deleteDocument(id){const d=state.documents.find(x=>x.id===id);if(!d)return;closeDialog('#document-dialog');if(!await confirmAction('删除这份资料？',`“${d.title}”及其检索片段将从资料库移除。此操作无法撤销；也可以先归档。`))return;try{await request(`/api/documents/${encodeURIComponent(id)}`,{method:'DELETE'});toast('资料已删除，检索内容已同步移除。');await loadDocuments();}catch(e){toast(e.message,'error');}}
function bytes(n){return n<1024?`${n} B`:n<1024*1024?`${(n/1024).toFixed(1)} KB`:`${(n/1024/1024).toFixed(1)} MB`;}
function renderQueue(){const queue=$('#upload-queue');if(!queue)return;queue.replaceChildren();state.files.forEach((item,index)=>{const row=node('li','file-item'),copy=node('div');copy.append(node('div','file-name',item.file.name),node('div','file-meta',`${bytes(item.file.size)} · ${item.file.name.split('.').pop().toUpperCase()}`));const label=node('div',`file-state ${item.phase==='error'?'error':item.phase==='done'?'success':''}`,item.label||'等待上传');label.setAttribute('aria-live','polite');copy.append(label);if(item.phase==='uploading'){const progress=node('progress','file-progress');progress.max=item.total||item.file.size||1;progress.value=item.loaded||0;progress.setAttribute('aria-label',`${item.file.name} 上传字节`);copy.append(progress);}if(item.phase==='processing'){const progress=node('progress','file-progress');progress.setAttribute('aria-label',`${item.file.name} 正在解析并入库`);copy.append(progress);}const remove=button('移除','file-remove btn ghost small',()=>{state.files.splice(index,1);renderQueue();});remove.disabled=state.uploading;row.append(copy,remove);queue.append(row);});}
function addFiles(files){if(state.uploading)return;const rejected=[];[...files].forEach(file=>{if(!/\.(pdf|docx|txt|md)$/i.test(file.name)){rejected.push(file.name);return;}if(state.files.some(x=>x.file.name===file.name&&x.file.size===file.size&&x.file.lastModified===file.lastModified))return;state.files.push({file,documentId:crypto.randomUUID(),phase:'waiting',label:'等待上传'});});formError('#upload-form-error',rejected.length?`不支持这些文件：${rejected.join('、')}。请选择 PDF、DOCX、TXT 或 Markdown。`:'');renderQueue();}
function switchImportMode(mode){if(state.uploading)return;state.mode=mode;show($('#file-import-panel'),mode==='file');show($('#text-import-panel'),mode==='text');$$('[data-import-mode]').forEach(b=>{const active=b.dataset.importMode===mode;b.classList.toggle('active',active);b.setAttribute('aria-selected',String(active));});if($('#paste-text'))$('#paste-text').required=mode==='text';if($('#upload-title'))$('#upload-title').required=mode==='text';formError('#upload-form-error');}
const wait=milliseconds=>new Promise(resolve=>setTimeout(resolve,milliseconds));
async function waitForIngestion(jobId, item) {
  const deadline = Date.now() + 180000;
  while (Date.now() < deadline) {
    const job = await request(`/api/ingestion-jobs/${encodeURIComponent(jobId)}`);
    if (job.status === 'completed') return job;
    if (job.status === 'failed') {
      item.requestKey=null;item.retryOf=job.job_id;
      throw new Error(job.error ? `解析或入库失败：${job.error}` : '文件解析或入库失败。');
    }
    item.phase = 'processing';
    item.label = job.status === 'queued' ? '文件已接收，等待处理…' : '正在解析并建立检索片段…';
    renderQueue();
    await wait(600);
  }
  throw new Error('后台处理超时，请稍后到文档中心确认结果，避免重复导入。');
}

function uploadFile(form, item) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', '/api/documents/upload');
    item.requestKey ||= crypto.randomUUID();
    xhr.setRequestHeader('Idempotency-Key',item.requestKey);
    for(const [key,value] of Object.entries(auth.headers()))xhr.setRequestHeader(key,value);
    xhr.timeout = 120000;
    item.phase = 'uploading';
    item.label = '正在上传文件…';
    renderQueue();
    xhr.upload.addEventListener('progress', event => {
      item.loaded = event.loaded;
      item.total = event.total;
      item.label = event.lengthComputable
        ? `已发送 ${bytes(event.loaded)} / ${bytes(event.total)}`
        : `已发送 ${bytes(event.loaded)}`;
      renderQueue();
    });
    xhr.upload.addEventListener('load', () => {
      item.phase = 'processing';
      item.label = '文件已发送，正在校验…';
      renderQueue();
    });
    xhr.addEventListener('load', () => {
      let payload = {};
      try { payload = JSON.parse(xhr.responseText); } catch {}
      if (xhr.status === 202) {
        if (payload?.job_id) waitForIngestion(payload.job_id, item).then(resolve, reject);
        else reject(new Error('服务未返回上传任务编号。'));
        return;
      }
      const message = errorMessage(payload, `文件上传失败（${xhr.status}）。`);
      const prefix = [413, 415, 422].includes(xhr.status) ? '上传校验失败：' : '';
      reject(new Error(prefix + message));
    });
    xhr.addEventListener('error', () => reject(new Error('网络连接失败，请检查本地服务。')));
    xhr.addEventListener('timeout', () => reject(new Error('文件上传超时，请稍后检查资料库，避免重复导入。')));
    xhr.send(form);
  });
}
async function submitUpload(event){event.preventDefault();if(state.uploading)return;formError('#upload-form-error');show($('#upload-result'),false);const metadata={title:value('#upload-title'),version:value('#upload-version'),population:value('#upload-population')||'general',status:value('#upload-status')||'current',source_url:value('#upload-source'),source_date:value('#upload-date')},id=value('#upload-document-id'),pending=state.files.filter(x=>x.phase!=='done');try{validateSource(metadata.source_url);if(state.mode==='file'&&!pending.length)throw new Error('请先选择需要上传的文件。');if(state.mode==='text'&&(!metadata.title||!value('#paste-text')))throw new Error('请填写资料标题和正文。');if(state.retryOf&&(state.mode!=='file'||pending.length!==1))throw new Error('恢复任务时请仅选择一个替换文件。');if(state.mode==='file'&&id&&pending.length>1)throw new Error('替换指定文档时只能上传一个文件，避免多个文件覆盖同一份资料。');}catch(e){formError('#upload-form-error',e.message);return;}state.uploading=true;const submit=$('#upload-submit'),originalLabel=submit.textContent;submit.disabled=true;submit.textContent='处理中…';if($('#upload-reset'))$('#upload-reset').disabled=true;let success=0,failure=0;try{if(state.mode==='text'){await request('/api/documents',{method:'POST',body:JSON.stringify({...metadata,id:id||null,text:value('#paste-text'),metadata:{}})});success++;}else{for(const item of pending){const form=new FormData();form.append('file',item.file);Object.entries(metadata).forEach(([k,v])=>form.append(k,k==='title'&&!v?item.file.name.replace(/\.[^.]+$/,''):v));form.append('document_id',id||item.documentId);if(state.retryOf||item.retryOf)form.append('retry_of',state.retryOf||item.retryOf);try{await uploadFile(form,item);item.phase='done';item.label='已解析并入库';success++;}catch(e){item.phase='error';item.label=e.message;failure++;}renderQueue();}}const result=$('#upload-result');if(result){result.classList.toggle('error',Boolean(failure));result.textContent=`${success} 份资料导入成功${failure?`，${failure} 份失败，请检查文件旁的错误后重试`:metadata.status==='archived'?'，已归档，不参与默认问答':'，后续问答将使用新资料'}。`;show(result);}if(success){state.retryOf=null;toast(`${success} 份资料已导入。`);await loadDocuments();}if(failure)toast(`${failure} 份文件未导入，请查看具体错误。`,'error');}catch(e){formError('#upload-form-error',e.message);}finally{state.uploading=false;submit.disabled=false;submit.textContent=originalLabel;if($('#upload-reset'))$('#upload-reset').disabled=false;renderQueue();}}
function updateChatScope(){if(userSurface){setText('#chat-scope-caption','仅使用已审核的现行资料');return;}const d=state.documents.find(x=>x.id===value('#chat-document')),parts=[d?d.title:'全部现行资料'];if(value('#chat-version'))parts.push(`版本 ${value('#chat-version')}`);if(value('#chat-population'))parts.push(populationLabel(value('#chat-population')));setText('#chat-scope-caption',`${parts.join(' · ')}。每轮独立检索；问答记录保存在当前账号中。`);}
function readChatFilters(){const filters={status:'current'};for(const [s,k]of[['#chat-document','document_id'],['#chat-population','population'],['#chat-version','version']])if(value(s))filters[k]=value(s);return $('#chat-top-k')?{filters,top_k:Number(value('#chat-top-k'))||5}:{filters};}
async function ensureConversation(title=""){if(state.conversationId)return state.conversationId;const conversation=await request('/api/conversations',{method:'POST',body:JSON.stringify({title:title.slice(0,80)})});if(!conversation.id)throw new Error('服务未返回会话编号。');state.conversationId=conversation.id;sessionStorage.setItem(conversationKey(),conversation.id);return conversation.id;}
async function streamConversation(conversationId,payload,signal,onEvent){const response=await fetch(`/api/conversations/${encodeURIComponent(conversationId)}/messages/stream`,{method:'POST',signal,headers:{'Content-Type':'application/json',...auth.headers()},body:JSON.stringify(payload)});if(!response.ok){if(response.status===401)location.assign(userSurface?'/login':'/login?next=/admin');const body=await response.json().catch(()=>({}));throw new Error(errorMessage(body,`请求失败（${response.status}）。`));}if(!response.body)throw new Error('浏览器不支持流式响应。');const reader=response.body.getReader(),decoder=new TextDecoder();let buffer='';while(true){const {value:chunk,done}=await reader.read();buffer+=decoder.decode(chunk||new Uint8Array(),{stream:!done});let boundary;while((boundary=buffer.indexOf('\n\n'))>=0){const block=buffer.slice(0,boundary);buffer=buffer.slice(boundary+2);const event=block.match(/^event:\s*(.+)$/m)?.[1],raw=block.match(/^data:\s*(.+)$/m)?.[1];if(event&&raw){let parsed;try{parsed=JSON.parse(raw);}catch{throw new Error('服务返回了无法识别的流式消息。');}onEvent(event,parsed);}}if(done)break;}}
function renderPersistedMessage(message){if(message.role==='user'){appendMessage('user',message.content);return;}const article=appendMessage('assistant');const result={answer:message.content,sources:Array.isArray(message.sources)?message.sources:[],refused:Boolean(message.metadata?.refused),reason:message.metadata?.reason,claims:message.metadata?.claims};article.append(answerContent(String(result.answer||''),result));if(result.refused)article.append(node('div','refusal-label',result.reason==='out_of_scope'?'范围限制 · 不提供个体诊疗或调药建议':'未生成实质回答 · 现有资料不足或引用校验未通过'));const footer=node('div','message-footer');footer.append(button(`查看本轮 ${result.sources.length} 个来源`,'btn ghost small',()=>revealSources(result)),node('span','',`已保存 · ${result.sources.length} 个来源快照`));article.append(footer);window.medciteP1?.attachFeedback(article,state.conversationId,message.id);}
async function restoreConversation(){if(!state.conversationId)return;try{const conversation=await request(`/api/conversations/${encodeURIComponent(state.conversationId)}`);state.messages=[];$('#chat-messages')?.replaceChildren();for(const message of conversation.messages||[]){renderPersistedMessage(message);if(message.role==='assistant')state.messages.push({question:'',answer:message.content,sources:Array.isArray(message.sources)?message.sources:[]});}if((conversation.messages||[]).length)show($('#chat-empty'),false);const last=[...(conversation.messages||[])].reverse().find(message=>message.role==='assistant');if(last)renderSources({question:'本会话最近一次回答',sources:last.sources||[]});}catch(error){if(error.status===404){state.conversationId=null;sessionStorage.removeItem(conversationKey());}else toast('无法恢复上一轮会话。','error');}}
function renderSources(message,focusedId=null){state.selectedMessage=message;const target=$('#chat-sources');if(!target)return;target.replaceChildren();const sources=message?.sources||[];setText('#source-count',String(sources.length));show($('#chat-sources-empty'),!sources.length);sources.forEach(source=>{const card=node('details','source-card');card.dataset.sourceId=String(source.id);card.open=focusedId===source.id;const summary=node('summary','source-header');summary.append(node('span','source-number',`[${source.id}]`),node('span','',source.title||'未命名来源'));card.append(summary,node('div','source-meta',`${populationLabel(source.population)} · ${source.version||'未标版本'} · ${source.source_date||'日期未标注'}`),node('p','source-text',source.text||''));if(source.metadata?.source_kind==='synthetic_project_policy')card.append(node('div','source-meta','合成项目政策 · 非医学指南'));if(!userSurface)card.append(node('div','source-meta',`文档 ${source.document_id} · 片段 ${source.chunk_id}`));const section=source.metadata?.chunk?.section;if(section)card.append(node('div','source-meta',section));const actions=node('div','evidence-source-actions');const pageLink=window.medciteEvidence?.sourceButton(source,request);if(pageLink)actions.append(pageLink);const url=safeURL(source.source_url||source.source);if(url){const link=node('a','source-link','打开发布来源 ↗');link.href=url;link.target='_blank';link.rel='noopener noreferrer';actions.append(link);}if(actions.childElementCount)card.append(actions);target.append(card);if(focusedId===source.id)requestAnimationFrame(()=>{if($('#source-pdf-dialog')?.open)return;card.scrollIntoView({behavior:'smooth',block:'nearest'});summary.focus({preventScroll:true});});});if(message)target.setAttribute('aria-label',`问题“${message.question||'本轮回答'}”的检索来源`);else target.removeAttribute('aria-label');}
function answerContent(answer,message){const content=node('div','message-content'),references=new Set(message.sources.map(s=>s.id)),pattern=/\[([1-9][0-9]*)\]/g;let cursor=0;for(const match of answer.matchAll(pattern)){content.append(document.createTextNode(answer.slice(cursor,match.index)));const id=Number(match[1]);if(references.has(id)){const cite=button(`[${id}]`,'citation-button',()=>{
  renderSources(message,id);
  const source=message.sources.find(item=>item.id===id);
  const evidence=(message.claims||message.metadata?.claims||[]).flatMap(claim=>claim.evidence||[]).filter(item=>item.citation_id===id&&item.field==='text');
  window.medciteEvidence?.openPage(source,request,evidence.length===1?evidence[0].quote:'');
});cite.setAttribute('aria-label',`查看本轮回答的来源 ${id}`);content.append(cite);}else content.append(document.createTextNode(match[0]));cursor=match.index+match[0].length;}content.append(document.createTextNode(answer.slice(cursor)));return content;}
function appendMessage(kind,text=''){const article=node('article',`message ${kind}`);article.append(node('div','message-role',kind==='user'?'你':'资料助手'));if(text)article.append(node('div','message-content',text));$('#chat-messages')?.append(article);show($('#chat-empty'),false);return article;}
function setChatBusy(yes){state.pending=yes;const submit=$('#ask-submit');if(submit){submit.disabled=yes;const label=submit.querySelector('span');if(label)label.textContent=yes?'正在回答':'发送';else submit.textContent=yes?'正在回答':'发送';submit.setAttribute('aria-label',yes?'正在回答，请稍候':'发送问题');}setText('#chat-status',yes?'正在检索资料并生成带引用的回答，请稍候。':'会话与来源快照保存在当前账号 · 仅提供科普与资料解释');$('#question-form')?.setAttribute('aria-busy',String(yes));}
async function askQuestion(question,options=readChatFilters()){if(state.pending)return;if(!auth.user){location.assign('/login');return;}if(!question.trim()||question.trim().length>8000){toast('请输入 1–8000 字的问题。','error');return;}question=question.trim();appendMessage('user',question);const article=appendMessage('assistant'),pending=node('div','loading-dots','正在连接资料会话…');pending.setAttribute('role','status');article.append(pending);if($('#question-input'))$('#question-input').value='';updateComposer();setChatBusy(true);const controller=new AbortController();state.chatController=controller;const timeout=setTimeout(()=>controller.abort('timeout'),150000);article.scrollIntoView({behavior:'smooth',block:'nearest'});let finalResult=null;try{const conversationId=await ensureConversation(question);await streamConversation(conversationId,{message:question,...options},controller.signal,(event,payload)=>{if(event==='retrieval_started')pending.textContent='正在检索资料…';if(event==='sources_ready'){pending.textContent=`已找到 ${Array.isArray(payload.sources)?payload.sources.length:0} 个来源，正在生成回答…`;renderSources({question,sources:payload.sources||[]});}if(event==='final')finalResult=payload;if(event==='error')throw new Error(payload.detail||'会话处理失败，请稍后重试。');});if(controller.signal.aborted||!finalResult)return;const result={...finalResult,question,sources:Array.isArray(finalResult.sources)?finalResult.sources:[]};state.messages.push(result);loadPersonalHistory();pending.remove();article.append(answerContent(String(result.answer||'服务未返回回答。'),result));if(result.refused)article.append(node('div','refusal-label',result.reason==='out_of_scope'?'范围限制 · 不提供个体诊疗或调药建议':'未生成实质回答 · 现有资料不足或引用校验未通过'));const footer=node('div','message-footer');footer.append(button(`查看本轮 ${result.sources.length} 个来源`,'btn ghost small',()=>revealSources(result)),node('span','',userSurface?'回答与引用来源已保存在本轮记录中。':'已保存来源快照 · 引用语义支持仍需人工审核'));article.append(footer);window.medciteP1?.attachFeedback(article,state.conversationId,result.message?.id);renderSources(result);}catch(e){if(controller.signal.aborted&&controller.signal.reason!=='timeout')return;pending.remove();article.append(node('div','message-content',controller.signal.reason==='timeout'?'等待回答超时，请稍后重试。':e.message));article.append(button('重试这个问题','btn secondary small',()=>askQuestion(question,options)));toast('本轮问答未完成。','error');}finally{clearTimeout(timeout);if(state.chatController===controller){state.chatController=null;setChatBusy(false);}}}
function newChat(){if(userSurface)location.hash='chat';if(state.chatController)state.chatController.abort('new_chat');state.chatController=null;state.conversationId=null;sessionStorage.removeItem(conversationKey());state.messages=[];state.selectedMessage=null;$('#chat-messages')?.replaceChildren();show($('#chat-empty'));renderSources(null);setChatBusy(false);loadPersonalHistory();if($('#question-input'))$('#question-input').value='';updateComposer();collapseMobileHistory();$('#question-input')?.focus();}
async function checkHealth(){try{await request('/health');$('#service-status')?.classList.add('online');setText('#service-label','服务已连接');}catch{$('#service-status')?.classList.remove('online');setText('#service-label','服务未连接');}}
function auditReviewStatus(document){return document.medical_review||document.metadata?.medical_review||'pending';}
function auditReviewLabel(status){return({pending:'待审核',approved:'已通过',rejected:'未通过',not_applicable:'不适用'})[status]||'待审核';}
function auditReviewBadge(status){return node('span',`audit-status ${status}`,auditReviewLabel(status));}
function updateAuditSummary(){const reviewed=state.documents.filter(d=>auditReviewStatus(d)==='approved').length,pending=state.documents.filter(d=>auditReviewStatus(d)==='pending').length;setText('#audit-pending-count',pending);setText('#audit-approved-count',reviewed);const messages=state.audit.conversation?.messages||[];const claims=messages.filter(m=>m.role==='assistant').reduce((total,m)=>total+(Array.isArray(m.metadata?.claims)?m.metadata.claims.length:0),0);setText('#audit-claim-count',claims);}
function renderAuditDocuments(){const list=$('#audit-document-list');if(!list)return;const selected=value('#audit-document-status')||'pending',documents=state.documents.filter(document=>selected==='all'||auditReviewStatus(document)===selected);list.replaceChildren();documents.forEach(document=>{const row=button('','audit-row',()=>selectAuditDocument(document.id));row.classList.toggle('selected',state.audit.documentId===document.id);const copy=node('span','audit-row-copy');copy.append(node('strong','',document.title),node('small','',`${populationLabel(document.population)} · ${document.version||'未标版本'}`));row.append(copy,auditReviewBadge(auditReviewStatus(document)));list.append(row);});setText('#audit-document-count',`${documents.length} 份`);show($('#audit-document-empty'),state.loaded&&!documents.length);updateAuditSummary();}
async function selectAuditDocument(id) {
  const document = state.documents.find(item => item.id === id);
  if (!document) return;
  state.audit.documentId = id;
  state.audit.documentRevision = document.revision;
  renderAuditDocuments();
  setText('#audit-document-title', document.title);
  setText('#audit-document-meta', `${populationLabel(document.population)} · ${document.version || '未标版本'} · ${document.source_date || '日期未标注'}`);
  const body = $('#audit-document-body');
  if (!body) return;
  body.replaceChildren();
  const scope = node('div', 'audit-document-scope');
  scope.append(auditReviewBadge(auditReviewStatus(document)), node('p', '', '审核仅适用于当前原文；正文、来源或适用范围变更后，需要重新审核。'));
  body.append(scope);
  const pane = window.medciteEvidence?.auditPane(document, request);
  if (pane) body.append(pane);
  body.append(node('h3', 'audit-section-title', '资料全文'));
  const text = node('div', 'audit-source-text', document.text);
  text.tabIndex = 0;
  text.setAttribute('role', 'region');
  text.setAttribute('aria-label', '待审核资料全文');
  body.append(text);
  const url = safeURL(document.source_url);
  if (url) {
    const link = node('a', 'source-link', '打开原始来源');
    link.href = url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    body.append(link);
  }
  const history = node('div', 'audit-history');
  history.append(node('h3', 'audit-section-title', '审核记录'), node('p', 'audit-history-loading', '正在读取记录…'));
  body.append(history);
  show($('#document-review-form'), true);
  setText('#audit-review-status', `当前状态：${auditReviewLabel(auditReviewStatus(document))}`);
  $('#audit-document-decision').value = auditReviewStatus(document) === 'rejected' ? 'rejected' : 'approved';
  try {
    const result = await request(`/api/documents/${encodeURIComponent(id)}/reviews`);
    history.replaceChildren(node('h3', 'audit-section-title', '审核记录'));
    const reviews = Array.isArray(result.reviews) ? result.reviews : [];
    if (!reviews.length) {
      history.append(node('p', 'audit-empty-copy', '尚未提交医学审核记录。'));
      return;
    }
    reviews.slice().reverse().forEach(review => {
      const entry = node('article', 'audit-history-entry');
      entry.append(auditReviewBadge(review.status), node('strong', '', review.reviewer || '未标注审核人'), node('time', '', review.reviewed_at || ''));
      entry.append(node('p', 'audit-history-version', review.is_current ? '适用于当前内容' : review.document_revision ? '历史内容的审核记录，不代表当前资料已通过' : '旧审核记录未关联内容版本，需要重新审核'));
      if (review.notes) entry.append(node('p', '', review.notes));
      history.append(entry);
    });
  } catch (error) {
    history.replaceChildren(node('p', 'inline-error', error.message));
  }
}
async function submitDocumentReview(event) {
  event.preventDefault();
  const id = state.audit.documentId;
  const revision = state.audit.documentRevision;
  const reviewer = auth.user?.display_name;
  if (!id) return;
  if (!reviewer) {
    formError('#audit-error', '请填写审核人后再保存。');
    $('#audit-reviewer')?.focus();
    return;
  }
  if (!revision) {
    formError('#audit-error', '请刷新审核列表并重新核对原文后再提交。');
    return;
  }
  const submit = $('#audit-document-submit');
  submit.disabled = true;
  const originalLabel = submit.textContent;
  submit.textContent = '正在保存…';
  formError('#audit-error');
  try {
    const updated = await request(`/api/documents/${encodeURIComponent(id)}/reviews`, {
      method: 'POST',
      body: JSON.stringify({status: value('#audit-document-decision'), reviewer, notes: value('#audit-review-notes'), revision}),
    });
    const index = state.documents.findIndex(document => document.id === id);
    if (index >= 0) state.documents[index] = updated;
    $('#audit-review-notes').value = '';
    toast('资料审核记录已保存。');
    if (state.audit.documentId === id) await selectAuditDocument(id);
    renderAuditDocuments();
  } catch (error) {
    if (error.status === 409 || error.status === 404) {
      await loadDocuments();
      renderAuditDocuments();
      if (state.audit.documentId === id) {
        if (state.documents.some(document => document.id === id)) await selectAuditDocument(id);
        else {
          state.audit.documentId = null;
          state.audit.documentRevision = null;
          show($('#document-review-form'), false);
          setText('#audit-document-title', '资料已删除');
          $('#audit-document-body').replaceChildren(node('p', 'audit-empty-copy', '这份资料已被删除，请选择其他资料。'));
        }
      }
    }
    formError('#audit-error', error.message);
  } finally {
    submit.disabled = false;
    submit.textContent = originalLabel;
  }
}
function switchAuditTab(tab){state.audit.tab=tab;const documents=tab==='documents';show($('#audit-documents-view'),documents);show($('#audit-claims-view'),!documents);$$('[data-audit-tab]').forEach(button=>{const active=button.dataset.auditTab===tab;button.classList.toggle('active',active);button.setAttribute('aria-selected',String(active));});if(!documents)loadAuditConversations();}
function renderAuditConversations(){const select=$('#audit-conversation');if(!select)return;const old=state.audit.conversationId;select.replaceChildren();if(!state.audit.conversations.length){const option=node('option','','暂无可审核会话');option.value='';select.append(option);}else state.audit.conversations.forEach(conversation=>{const option=node('option','',conversation.title||`会话 · ${String(conversation.updated_at||'').slice(0,16)}`);option.value=conversation.id;select.append(option);});if(state.audit.conversations.some(item=>item.id===old))select.value=old;else if(state.audit.conversations[0])select.value=state.audit.conversations[0].id;setText('#audit-conversation-count',String(state.audit.conversations.length));}
function claimReviewFor(message,index){const reviews=Array.isArray(message.metadata?.claim_reviews)?message.metadata.claim_reviews:[];return reviews.filter(review=>review?.claim_index===index).at(-1);}
function renderAuditClaims(){const list=$('#audit-message-list'),conversation=state.audit.conversation;if(!list)return;list.replaceChildren();const messages=(conversation?.messages||[]).filter(message=>message.role==='assistant'&&Array.isArray(message.metadata?.claims)&&message.metadata.claims.length);messages.forEach(message=>{const claims=message.metadata.claims.length,row=button('','audit-row',()=>selectAuditMessage(message.id));row.classList.toggle('selected',state.audit.messageId===message.id);const copy=node('span','audit-row-copy');copy.append(node('strong','',message.content.slice(0,48)+(message.content.length>48?'…':'')),node('small','',`${claims} 条结论 · ${message.created_at||''}`));row.append(copy,node('span','audit-count',`${claims}`));list.append(row);});show($('#audit-message-empty'),Boolean(conversation)&&!messages.length);updateAuditSummary();}
function selectAuditMessage(messageId){const message=state.audit.conversation?.messages?.find(item=>item.id===messageId);if(!message)return;state.audit.messageId=messageId;renderAuditClaims();setText('#audit-claim-title','结论与证据核对');setText('#audit-claim-meta',`${message.created_at||'本次回答'} · ${message.sources?.length||0} 个来源快照`);const body=$('#audit-claim-body');body.replaceChildren();const claims=message.metadata.claims||[];claims.forEach((claim,index)=>{const entry=node('article','audit-claim');const heading=node('div','audit-claim-heading');heading.append(node('span','audit-claim-index',`结论 ${index+1}`),node('p','',claim.text||'未提供结论文本'));const review=claimReviewFor(message,index);if(review)heading.append(auditReviewBadge(review.support==='supported'?'approved':'rejected'));else heading.append(auditReviewBadge('pending'));entry.append(heading);const evidence=Array.isArray(claim.evidence)?claim.evidence:[];if(evidence.length){const list=node('div','audit-evidence');evidence.forEach(item=>{const source=(message.sources||[]).find(source=>source.id===item.citation_id),quote=node('blockquote','',item.quote||'');const meta=node('small','',`来源 [${item.citation_id}] · ${source?.title||'本轮来源快照'}`);const wrap=node('div','audit-evidence-item');wrap.append(meta,quote);const pdf=window.medciteEvidence?.sourceButton(source,request,item.field==='text'?item.quote:'');if(pdf)wrap.append(pdf);entry.append(wrap);});}else entry.append(node('p','audit-empty-copy','此结论没有可展示的摘录，需回到来源快照进一步核对。'));if(review?.notes)entry.append(node('p','audit-review-note',`最近意见：${review.notes}`));const actions=node('div','audit-claim-actions');actions.append(button('证据支持','btn secondary small',()=>reviewAuditClaim(index,'supported')),button('证据不足','btn ghost small danger',()=>reviewAuditClaim(index,'unsupported')));entry.append(actions);body.append(entry);});const form=$('#audit-claim-form');show(form,true);if(!$('#audit-claim-reviewer')){const reviewer=node('div','form-field');reviewer.append(node('label','', '审核人'));const input=document.createElement('input');input.id='audit-claim-reviewer';input.maxLength=500;input.value=auth.user?.display_name||'';input.readOnly=true;reviewer.append(input);form.prepend(reviewer);}}
async function reviewAuditClaim(index,support){const conversationId=state.audit.conversationId,messageId=state.audit.messageId,reviewer=auth.user?.display_name;if(!conversationId||!messageId)return;if(!reviewer){formError('#audit-error','请填写审核人后再提交结论审核。');$('#audit-claim-reviewer')?.focus();return;}try{const updated=await request(`/api/conversations/${encodeURIComponent(conversationId)}/messages/${encodeURIComponent(messageId)}/claim-reviews`,{method:'POST',body:JSON.stringify({claim_index:index,support,reviewer,notes:value('#audit-claim-notes')})});const message=state.audit.conversation.messages.find(item=>item.id===messageId);if(message)Object.assign(message,updated);$('#audit-claim-notes').value='';toast(support==='supported'?'已记录“证据支持”。':'已记录“证据不足”。');selectAuditMessage(messageId);}catch(error){formError('#audit-error',error.message);}}
async function selectAuditConversation(id){if(!id)return;state.audit.conversationId=id;state.audit.messageId=null;try{state.audit.conversation=await request(`/api/conversations/${encodeURIComponent(id)}`);renderAuditClaims();const first=(state.audit.conversation.messages||[]).find(message=>message.role==='assistant'&&Array.isArray(message.metadata?.claims)&&message.metadata.claims.length);if(first)selectAuditMessage(first.id);}catch(error){formError('#audit-error',error.message);}}
async function loadAuditConversations(){try{const result=await request('/api/conversations');state.audit.conversations=Array.isArray(result.conversations)?result.conversations:[];renderAuditConversations();const id=value('#audit-conversation');if(id)await selectAuditConversation(id);else{state.audit.conversation=null;renderAuditClaims();}}catch(error){formError('#audit-error',error.message);}}
async function loadAudit(){if(state.audit.loading)return;state.audit.loading=true;formError('#audit-error');try{await loadDocuments();renderAuditDocuments();await loadAuditConversations();if(state.audit.documentId&&state.documents.some(document=>document.id===state.audit.documentId))await selectAuditDocument(state.audit.documentId);}catch(error){formError('#audit-error',error.message);}finally{state.audit.loading=false;}}
function evaluationRate(value){return typeof value==='number'?`${Math.round(value*100)}%`:'—';}
const evaluationStrategyLabels={baseline:'词法融合',hybrid:'词法与向量','hybrid-rerank':'混合检索与重排'};
function evaluationRunLabel(report){
  if(report.has_retrieval_comparison)return '检索策略对照';
  if(report.mode==='live')return '真实模型评估';
  return evaluationStrategyLabels[report.retrieval_strategy]||'检索评估';
}
function evaluationProblemCount(report){
  const misses=new Set([...(report.retrieval_failures||[]),...(report.chunk_retrieval_failures||[])]);
  return Number(report.filter_violations||0)+Number(report.generation_errors||0)+misses.size
    +Number(report.missed_refusals||0)+Number(report.unexpected_refusals||0)+Number(report.citation_audit?.automated_judgment_errors||0);
}
function evaluationBadge(report){const problems=evaluationProblemCount(report);return node('span',`audit-status ${problems?'rejected':'approved'}`,problems?`${problems} 项待处理`:'无异常');}
function renderEvaluationReports(){const list=$('#evaluation-report-list');if(!list)return;list.replaceChildren();state.evaluations.reports.forEach(report=>{const row=button('','evaluation-report-row',()=>selectEvaluationReport(report.id));row.classList.toggle('selected',state.evaluations.reportId===report.id);const copy=node('span','evaluation-report-copy');copy.append(node('strong','',evaluationRunLabel(report)),node('small','',`${String(report.created_at||'未记录时间').replace('T',' ').slice(0,19)} · ${report.cases||0} 个用例`));row.append(copy,evaluationBadge(report));list.append(row);});setText('#evaluation-report-count',String(state.evaluations.reports.length));show($('#evaluation-report-empty'),!state.evaluations.reports.length);}
function evaluationCell(text,cls=''){return node('td',cls,text);}
function evaluationMilliseconds(value){
  return typeof value==='number'?`${Number(value.toFixed(1))} ms`:'—';
}
function evaluationTable(labels,className=''){
  const table=node('table',`evaluation-cases-table ${className}`),head=node('thead',''),heading=node('tr','');
  labels.forEach(label=>{
    const cell=node('th','',label);
    cell.scope='col';
    heading.append(cell);
  });
  head.append(heading);
  const rows=node('tbody','');
  table.append(head,rows);
  return {table,rows};
}
function renderEvaluationComparison(comparison){
  const {table,rows}=evaluationTable(['检索策略','文档召回','片段召回','P95 延迟','过滤越界'],'evaluation-comparison-table');
  for(const [strategy,metrics] of Object.entries(comparison)){
    const row=node('tr','');
    row.append(evaluationCell(evaluationStrategyLabels[strategy]||strategy),
      evaluationCell(evaluationRate(metrics.mean_document_recall)),evaluationCell(evaluationRate(metrics.mean_chunk_recall)),
      evaluationCell(evaluationMilliseconds(metrics.retrieval_p95_ms)),evaluationCell(String(metrics.filter_violations??'—')));
    rows.append(row);
  }
  const wrapper=node('div','table-scroll evaluation-comparison');
  const caption=node('caption','','同一题集与 Top K 下的检索对照');
  table.prepend(caption);
  wrapper.append(table);
  return wrapper;
}
function evaluationGenerationText(generation){
  if(!generation)return '未运行';
  if(generation.error_type)return `生成失败 (${generation.error_type})`;
  if(generation.refusal_verdict==='missed_refusal')return '应拒答，实际作答';
  if(generation.refusal_verdict==='unexpected_refusal')return '预期作答，实际拒答';
  if(generation.refused)return '已拒答';
  const audit=generation.citation_audit;
  if(audit?.judgment_status==='scored'){
    const coverage=typeof audit.reference_coverage==='number'?` · 要点覆盖 ${evaluationRate(audit.reference_coverage)}`:'';
    return `自动支持 ${evaluationRate(audit.claim_support)}${coverage}`;
  }
  if(audit?.judgment_status==='error')return '自动评估失败';
  if(typeof audit?.quote_coverage==='number')return `摘录核对 ${evaluationRate(audit.quote_coverage)}`;
  return generation.citation_numbers_valid?'引用编号通过':'待核对';
}
function renderEvaluationDetail(){
  const detail=state.evaluations.detail,body=$('#evaluation-detail-body');
  if(!body)return;
  body.replaceChildren();
  if(!detail){
    setText('#evaluation-detail-title','选择一份评估快照');
    setText('#evaluation-detail-meta','从左侧选择结果查看用例状态');
    body.append(node('p','audit-empty-copy','从左侧选择本机生成的评估报告。'));
    return;
  }
  setText('#evaluation-detail-title',evaluationRunLabel(detail));
  setText('#evaluation-detail-meta',`${String(detail.created_at||'未记录时间').replace('T',' ').slice(0,19)} · Top ${detail.top_k||'—'} · ${(detail.cases||[]).length} 个用例`);
  const metrics=node('dl','evaluation-metrics'),audit=detail.citation_audit||{};
  const scores=detail.retrieval_strategy?[
    ['文档平均召回',evaluationRate(detail.mean_document_recall)],['片段平均召回',evaluationRate(detail.mean_chunk_recall)],
    ['P95 检索延迟',evaluationMilliseconds(detail.retrieval_p95_ms)],['过滤越界',String(detail.filter_violations||0)],
  ]:[
    ['文档平均召回',evaluationRate(detail.mean_document_recall)],['全部命中',evaluationRate(detail.hit_all_rate)],
    ['过滤越界',String(detail.filter_violations||0)],['生成错误',String(detail.generation_errors||0)],
  ];
  if(detail.mode==='live'&&detail.retrieval_strategy){
    scores.push(['生成错误',String(detail.generation_errors||0)],['摘录核对',evaluationRate(audit.quote_coverage)]);
    if(audit.automated_judged_answers)scores.push(
      ['自动结论支持',evaluationRate(audit.automated_claim_support)],['自动要点覆盖',evaluationRate(audit.automated_reference_coverage)],
    );
    else scores.push(['应拒未拒',String(detail.missed_refusals??'—')],['过度拒答',String(detail.unexpected_refusals??'—')]);
  }
  for(const [label,metric] of scores){
    const item=node('div','');
    item.append(node('dt','',label),node('dd','',metric));
    metrics.append(item);
  }
  body.append(metrics);
  if(audit.automated_judged_answers)body.append(node('p','p1-meta evaluation-judgment-note',
    `自动评估了 ${audit.automated_judged_answers} 个回答。医学和引用审核状态见各用例的人工核对栏。`));
  if(detail.has_retrieval_comparison&&Object.keys(detail.retrieval_comparison||{}).length){
    body.append(renderEvaluationComparison(detail.retrieval_comparison));
  }
  const warnings=[];
  if(detail.retrieval_failures?.length)warnings.push(`文档未完整命中：${detail.retrieval_failures.join('、')}。`);
  if(detail.chunk_retrieval_failures?.length)warnings.push(`片段未完整命中：${detail.chunk_retrieval_failures.join('、')}。`);
  if(detail.generation_errors)warnings.push(`生成失败 ${detail.generation_errors} 次。请检查模型和网络配置再重试。`);
  if(audit.automated_judgment_errors)warnings.push(`自动引用评估失败 ${audit.automated_judgment_errors} 次。`);
  if(detail.missed_refusals||detail.unexpected_refusals)warnings.push(`应拒未拒 ${detail.missed_refusals||0} 题，过度拒答 ${detail.unexpected_refusals||0} 题。`);
  if(warnings.length)body.append(node('p','evaluation-warning',warnings.join(' ')));
  const tableWrap=node('div','table-scroll evaluation-case-scroll');
  const {table,rows}=evaluationTable(['用例','类别','检索','生成','人工核对']);
  for(const item of detail.cases||[]){
    const retrieval=item.retrieval||{},generation=item.generation;
    const error=generation?.error_type||['missed_refusal','unexpected_refusal'].includes(generation?.refusal_verdict);
    const chunkMiss=typeof retrieval.chunk_recall==='number'&&retrieval.chunk_recall<1;
    const row=node('tr',(!retrieval.hit_all&&retrieval.eligible)||chunkMiss||error?'needs-attention':'');
    const retrievalText=!retrieval.eligible?'不计入召回':retrieval.hit_all?'文档完整命中':`文档召回 ${evaluationRate(retrieval.document_recall)}`;
    const chunkText=typeof retrieval.chunk_recall==='number'?` · 片段 ${evaluationRate(retrieval.chunk_recall)}`:'';
    const caseCell=evaluationCell(item.case_id||'—');
    if(item.question)caseCell.title=item.question;
    row.append(caseCell,evaluationCell(item.category||'—'),evaluationCell(retrievalText+chunkText),
      evaluationCell(evaluationGenerationText(generation)),
      evaluationCell(item.human_review?.status==='approved'?'已完成':'待人工审核'));
    rows.append(row);
  }
  tableWrap.append(table);
  body.append(tableWrap);
}
async function selectEvaluationReport(id){state.evaluations.reportId=id;state.evaluations.detail=null;renderEvaluationReports();renderEvaluationDetail();formError('#evaluation-error');try{state.evaluations.detail=await request(`/api/evaluations/${encodeURIComponent(id)}`);renderEvaluationDetail();}catch(error){formError('#evaluation-error',error.message);}}
async function loadEvaluations(){if(state.evaluations.loading)return;state.evaluations.loading=true;formError('#evaluation-error');try{const result=await request('/api/evaluations');state.evaluations.reports=Array.isArray(result.reports)?result.reports:[];if(!state.evaluations.reports.length){state.evaluations.reportId=null;state.evaluations.detail=null;renderEvaluationReports();renderEvaluationDetail();return;}const selected=state.evaluations.reports.some(report=>report.id===state.evaluations.reportId)?state.evaluations.reportId:state.evaluations.reports[0].id;renderEvaluationReports();await selectEvaluationReport(selected);}catch(error){formError('#evaluation-error',error.message);}finally{state.evaluations.loading=false;}}
document.addEventListener('click',event=>{if(event.target.closest('#evaluation-refresh'))loadEvaluations();});
function setHistoryExpanded(expanded){
  const toggle=$('#history-toggle');
  if(!toggle)return;
  toggle.setAttribute('aria-expanded',String(expanded));
  show($('#history-content'),expanded);
}
function collapseMobileHistory(){
  if(window.matchMedia('(max-width:760px)').matches)setHistoryExpanded(false);
}
function updateComposer(){
  const input=$('#question-input');
  if(!input)return;
  setText('#question-count',`${input.value.length} / 8000`);
  input.style.height='auto';
  input.style.height=`${Math.min(input.scrollHeight,160)}px`;
}
function revealSources(message){
  renderSources(message);
  const panel=$('.sources-panel');
  if(!panel)return;
  if(window.matchMedia('(max-width:1200px)').matches){
    panel.scrollIntoView({behavior:window.matchMedia('(prefers-reduced-motion:reduce)').matches?'instant':'smooth',block:'start'});
  }
  panel.setAttribute('tabindex','-1');
  panel.focus({preventScroll:true});
}
async function loadPersonalHistory(){
  const list=$('#history-list');
  if(!list||!auth.user)return;
  formError('#history-error');
  try{
    const result=await request('/api/conversations');
    list.replaceChildren();
    const conversations=result.conversations||[];
    show($('#history-empty'),!conversations.length);
    setText('#history-empty','还没有问答记录，从一个问题开始。');
    for(const conversation of conversations){
      const item=button('','history-item',async()=>{
        if(state.pending){toast('请等待本轮回答结束后再切换会话。','error');return;}
        state.conversationId=conversation.id;
        if(userSurface)location.hash='chat';
        sessionStorage.setItem(conversationKey(),conversation.id);
        renderSources(null);
        await restoreConversation();
        collapseMobileHistory();
        $('#main-content')?.focus({preventScroll:true});
        loadPersonalHistory();
      });
      item.setAttribute('aria-current',String(state.conversationId===conversation.id));
      item.append(node('strong','',conversation.title||'新问答'),node('small','',`${conversation.message_count||0} 条消息 · ${String(conversation.updated_at||'').slice(0,10)}`));
      list.append(item);
    }
  }catch(error){formError('#history-error',error.message);}
}
document.addEventListener('medcite-reupload',event=>{
 if(state.uploading){toast('请等待当前上传结束后再恢复任务。','error');return;}
 const defaults=event.detail;$('#upload-form')?.reset();state.files=[];state.retryOf=defaults.retry_of;
 const fields={id:'document-id',title:'title',version:'version',population:'population',status:'status',source_url:'source',source_date:'date'};
 for(const [key,field] of Object.entries(fields)){const input=$('#upload-'+field);if(input&&defaults[key]!==undefined)input.value=key==='population'?populationLabel(defaults[key]):defaults[key];}
 switchImportMode('file');renderQueue();formError('#upload-form-error');show($('#upload-result'),true);setText('#upload-result','正在恢复失败任务。请选择一份修正后的原文件，上传后会保留与原任务的关联。');location.hash='upload';
});
document.addEventListener('medcite-open-document',async event=>{await loadDocuments();location.hash='documents';previewDocument(event.detail);});
async function bind(){
await auth.ready;
if(!userSurface){if(!auth.user){location.replace('/login?next=/admin');return;}if(!auth.user.roles.some(role=>['admin','curator','reviewer'].includes(role))){location.replace('/');return;}}
if(auth.error){setText(userSurface?'#user-login-note':'#staff-status',auth.error);return;}
state.conversationId=auth.user?sessionStorage.getItem(conversationKey()):null;
setText('#identity-name',auth.user?.display_name||'');show($('#login-link'),!auth.user);show($('#logout-button'),Boolean(auth.user));show($('#admin-link'),Boolean(auth.user?.roles.some(role=>['admin','curator','reviewer'].includes(role))));show($('#user-login-note'),!auth.user);
$$('[data-route]').forEach(e=>{if(!routeAllowed(e.dataset.route))e.remove();});
if(!canWrite())['#document-dialog-delete','#document-dialog-edit','#document-dialog-archive','.library-banner'].forEach(s=>show($(s),false));
if($('#audit-reviewer')){$('#audit-reviewer').value=auth.user?.display_name||'';$('#audit-reviewer').readOnly=true;}
$('#logout-button')?.addEventListener('click',async()=>{try{await auth.logout();}catch(error){toast(error.message,'error');}});
$('#new-chat-heading')?.addEventListener('click',newChat);
if(userSurface){
  const mobileHistory=window.matchMedia('(max-width:760px)');
  const syncHistory=()=>setHistoryExpanded(!mobileHistory.matches);
  syncHistory();
  mobileHistory.addEventListener('change',syncHistory);
  $('#history-toggle')?.addEventListener('click',()=>setHistoryExpanded($('#history-toggle').getAttribute('aria-expanded')!=='true'));
}

window.medciteP1?.init();window.medciteP2?.init();window.medciteEvidence?.initRetrieval(request);
document.body.dataset.ready='true';show($('#staff-status'),false);
$$('[data-route]').forEach(e=>e.addEventListener('click',event=>{if(e.tagName!=='A'){event.preventDefault();location.hash=e.dataset.route;}}));window.addEventListener('hashchange',navigate);
$('#sidebar-toggle')?.addEventListener('click',()=>{
  const sidebar=$('#app-sidebar'),open=!sidebar.classList.contains('is-open');
  if(!open){closeSidebar();return;}
  sidebar.inert=false;
  sidebar.classList.add('is-open');
  show($('#sidebar-overlay'),true);
  $('#sidebar-toggle').setAttribute('aria-expanded','true');
  sidebar.querySelector('a')?.focus({preventScroll:true});
});
const mobileNavigation=window.matchMedia('(max-width:760px)');
mobileNavigation.addEventListener('change',closeSidebar);
$('#sidebar-overlay')?.addEventListener('click',closeSidebar);
document.addEventListener('keydown',e=>{
  const sidebar=$('#app-sidebar');
  if(!sidebar?.classList.contains('is-open'))return;
  if(e.key==='Escape'){closeSidebar();return;}
  if(e.key!=='Tab')return;
  const links=$$('a[href],button:not([disabled])',sidebar),first=links[0],last=links[links.length-1];
  if(e.shiftKey&&document.activeElement===first){e.preventDefault();last?.focus();}
  else if(!e.shiftKey&&document.activeElement===last){e.preventDefault();first?.focus();}
});
['#doc-search','#doc-status','#doc-population'].forEach(s=>$(s)?.addEventListener(s==='#doc-search'?'input':'change',()=>{state.page=1;renderDocuments();}));$('#doc-refresh')?.addEventListener('click',()=>{loadDocuments();checkHealth();});
$('#document-dialog-edit')?.addEventListener('click',()=>editDocument(state.activeDocument));$('#document-dialog-archive')?.addEventListener('click',()=>toggleArchive(state.activeDocument));$('#document-dialog-delete')?.addEventListener('click',()=>deleteDocument(state.activeDocument));$('#document-dialog-close')?.addEventListener('click',()=>closeDialog('#document-dialog'));$('#edit-form')?.addEventListener('submit',saveDocument);$('#edit-cancel')?.addEventListener('click',()=>closeDialog('#edit-dialog'));
$$('[data-close-dialog]').forEach(b=>b.addEventListener('click',()=>closeDialog(`#${b.dataset.closeDialog}`)));$('#confirm-accept')?.addEventListener('click',()=>resolveConfirm(true));$('#confirm-cancel')?.addEventListener('click',()=>resolveConfirm(false));$('#confirm-dialog')?.addEventListener('cancel',e=>{e.preventDefault();resolveConfirm(false);});$('#confirm-dialog')?.addEventListener('close',()=>{if(state.confirmResolve)resolveConfirm(false);});
$$('[data-import-mode]').forEach(b=>b.addEventListener('click',()=>switchImportMode(b.dataset.importMode)));$('#choose-files')?.addEventListener('click',e=>{e.preventDefault();$('#file-input')?.click();});$('#file-input')?.addEventListener('change',e=>{addFiles(e.target.files);e.target.value='';});const dropzone=$('#dropzone');if(dropzone){['dragenter','dragover'].forEach(t=>dropzone.addEventListener(t,e=>{e.preventDefault();dropzone.classList.add('drag-over');}));['dragleave','drop'].forEach(t=>dropzone.addEventListener(t,e=>{e.preventDefault();dropzone.classList.remove('drag-over');}));dropzone.addEventListener('drop',e=>addFiles(e.dataTransfer.files));dropzone.addEventListener('click',e=>{if(e.target.closest('#choose-files')||e.target===$('#file-input'))return;$('#file-input')?.click();});dropzone.addEventListener('keydown',e=>{if(e.target===dropzone&&(e.key==='Enter'||e.key===' ')){e.preventDefault();$('#file-input')?.click();}});}
$('#upload-form')?.addEventListener('submit',submitUpload);$('#upload-reset')?.addEventListener('click',e=>{e.preventDefault();if(state.uploading)return;$('#upload-form')?.reset();state.files=[];state.retryOf=null;renderQueue();formError('#upload-form-error');show($('#upload-result'),false);switchImportMode(state.mode);});
$('#question-form')?.addEventListener('submit',e=>{e.preventDefault();askQuestion(value('#question-input'));});$('#question-input')?.addEventListener('input',updateComposer);$('#question-input')?.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();if(!state.pending)$('#question-form')?.requestSubmit();}});$('#new-chat')?.addEventListener('click',newChat);['#chat-document','#chat-population','#chat-version','#chat-top-k'].forEach(s=>$(s)?.addEventListener('change',updateChatScope));$$('[data-question]').forEach(b=>b.addEventListener('click',()=>{location.hash='chat';$('#question-input').value=b.dataset.question;updateComposer();$('#question-input').focus();}));
$$('[data-audit-tab]').forEach(tab=>tab.addEventListener('click',()=>switchAuditTab(tab.dataset.auditTab)));$('#audit-document-status')?.addEventListener('change',renderAuditDocuments);$('#document-review-form')?.addEventListener('submit',submitDocumentReview);$('#audit-conversation')?.addEventListener('change',event=>selectAuditConversation(event.target.value));$('#audit-refresh')?.addEventListener('click',loadAudit);
navigate();switchImportMode('file');renderSources(null);updateChatScope();if(!userSurface){checkHealth();loadDocuments();}if(auth.user){restoreConversation();loadPersonalHistory();}
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',bind);else bind();
})();
