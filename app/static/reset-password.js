(() => {
  'use strict';
  let token=location.hash.slice(1);
  history.replaceState(null,'',location.pathname);
  const $=s=>document.querySelector(s);
  function error(message){$('#reset-error').textContent=message;$('#reset-error').hidden=!message;}
  if(!token){error('链接无效，请联系管理员重新生成。');$('#reset-submit').disabled=true;}
  $('#reset-password-form').addEventListener('submit',async event=>{
    event.preventDefault();if($('#reset-submit').disabled)return;
    const password=$('#new-password').value;
    if(password!==$('#confirm-password').value){error('两次输入的密码不一致。');return;}
    $('#reset-submit').disabled=true;error('');
    try{
      const response=await fetch('/api/auth/reset-password',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token,password})});
      if(!response.ok){const payload=await response.json();throw new Error(typeof payload.detail==='string'?payload.detail:'请检查新密码格式。');}
      token='';$('#reset-password-form').reset();$('#reset-password-form').hidden=true;$('#reset-success').hidden=false;
      localStorage.setItem('medcite-auth-change',String(Date.now()));
    }catch(problem){error(problem instanceof TypeError?'无法连接服务，请稍后重试。':problem.message);$('#reset-submit').disabled=false;}
  });
})();
