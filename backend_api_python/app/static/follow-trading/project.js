/* 会员项目详情留在原站布局，实际外链仅向管理员接口申请。@author wuyc */
(() => {
  'use strict';
  const $=id=>document.getElementById(id), projectId=location.pathname.split('/').pop();
  let token=localStorage.getItem('Access-Token')||'';
  try {const parsed=JSON.parse(token);token=typeof parsed==='string'?parsed:parsed.value||parsed.token||'';} catch {}
  /** 身份失效或会员到期时清空内容，避免长期打开页面保留旧权限。@author wuyc */
  function clear(message) {
    $('projectDetail').hidden=true;$('adminAddresses').hidden=true;
    $('sourceAddress').replaceChildren();$('targetAddress').replaceChildren();
    $('projectStatus').hidden=false;$('projectStatus').textContent=message;
  }
  async function api(path) {
    const response=await fetch('/api/follow-trading/'+path,{headers:{Authorization:'Bearer '+token},cache:'no-store'});
    const result=await response.json();
    if(!response.ok||result.code!==1)throw Error(response.status===401?'请先登录澄策账号，再访问会员项目。':result.msg||'项目暂不可用');
    return result.data;
  }
  /** 地址用文本节点构造，不接受调用方传入跳转地址。@author wuyc */
  function address(id,url) {
    const link=document.createElement('a');link.href=url;link.textContent=url;link.rel='noreferrer';
    $(id).replaceChildren(link);
  }
  let loading=false;
  async function load() {
    if(loading)return;loading=true;
    try {
      const data=await api('projects/'+encodeURIComponent(projectId));
      $('projectTitle').textContent=data.name+' · '+data.multiplier+'倍';
      $('projectDescription').textContent=data.description;
      $('recordScope').textContent=data.record_scope+'，并非本站模拟收益。';
      $('projectReturns').replaceChildren(...data.returns.map((value,i)=>{
        const box=document.createElement('div');box.className='stat';
        const number=document.createElement('strong');number.className=Number(value)<0?'negative':'ret';
        number.textContent=value===null?'未提供':(Number(value)>=0?'+':'')+Number(value).toLocaleString('zh-CN')+'%';
        const label=document.createElement('small');label.textContent=['近7天收益','近30天收益','近180天收益'][i];
        box.append(number,label);return box;
      }));
      $('projectDate').textContent='参考数据日期：'+data.data_date+'；尚未独立核验，非实时收益。';
      $('projectNote').textContent=data.note;
      $('projectRatio').textContent='参考仓位倍率：'+data.multiplier+'倍；参考最低本金：'+data.minimum_reference+' USDT。实际门槛与条件以交易所确认为准。';
      $('paperEntry').hidden=projectId!=='ly';
      $('projectDetail').hidden=false;$('projectStatus').hidden=true;
      $('adminAddresses').hidden=true;$('sourceAddress').replaceChildren();$('targetAddress').replaceChildren();
      const access=await api('projects/access');
      if(access.admin){const urls=await api('projects/'+encodeURIComponent(projectId)+'/addresses');address('sourceAddress',urls.source_url);address('targetAddress',urls.target_url);$('adminAddresses').hidden=false;}
    } catch(error){clear(error.message);} finally {loading=false;}
  }
  load();setInterval(()=>{if(!document.hidden)load();},30000);
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)load();});
})();
