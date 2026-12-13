/* 当前用户AI设置；密钥不回显、不放入URL或本地存储。@author wuyc */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  let ready = false, busy = false, dirty = false;
  const fields = ['aiProvider','aiBase','aiModel','aiCodeModel','aiKey','aiClearKey'];
  function token() {
    let value = localStorage.getItem('Access-Token') || '';
    try {const parsed = JSON.parse(value); value = typeof parsed === 'string' ? parsed : (parsed.value || parsed.token || '');} catch (_) {}
    return value;
  }
  async function api(method, path, data) {
    const response = await fetch('/api/settings/my-ai' + path, {method, cache:'no-store', headers:{'Content-Type':'application/json',Authorization:'Bearer '+token()}, ...(data ? {body:JSON.stringify(data)} : {})});
    const result = await response.json();
    if (!response.ok || result.code !== 1) throw Error(response.status === 401 ? '请先登录网站，再配置自己的AI模型。' : result.msg || '操作失败');
    return result.data;
  }
  function status(text) {$('aiStatus').textContent = text;}
  function lock(value) {busy=value; $('aiSave').disabled=value || !ready; $('aiTest').disabled=value || !ready || dirty;}
  function fill(data) {
    $('aiProvider').value=data.provider || 'custom'; $('aiBase').value=data.base_url || '';
    $('aiModel').value=data.model || ''; $('aiCodeModel').value=data.code_model || '';
    $('aiKey').value=''; $('aiClearKey').checked=false;
    $('aiKeyState').textContent=data.has_api_key ? '已保存密钥；留空保留原密钥，系统不会回显。' : '尚未保存密钥；自定义无密钥接口可留空。';
    $('aiAdmin').hidden=!data.admin;
    dirty=false; ready=true; lock(false);
  }
  fields.forEach(id => $(id).addEventListener('input', () => {dirty=true; lock(busy);}));
  $('aiForm').addEventListener('submit', async event => {
    event.preventDefault(); if (busy || !ready) return; lock(true);
    try {
      await api('PUT','',{provider:$('aiProvider').value,base_url:$('aiBase').value,model:$('aiModel').value,code_model:$('aiCodeModel').value,api_key:$('aiKey').value,clear_api_key:$('aiClearKey').checked});
      fill(await api('GET','')); status('已保存当前账号的AI配置，后续调用立即生效。');
    } catch(error) {status(error.message);} finally {lock(false);}
  });
  $('aiTest').addEventListener('click', async () => {
    if (busy || dirty || !ready) return; lock(true); status('正在使用当前账号已保存的模型测试连接…');
    try {const data=await api('POST','/test',{}); status('连接成功：'+data.model);} catch(error) {status(error.message);} finally {lock(false);}
  });
  lock(false);
  api('GET','').then(data => {fill(data); status(data.configured ? (data.source === 'administrator' ? '当前使用管理员已有的模型配置，仅管理员有效。' : '当前使用本账号独立保存的模型配置。') : '尚未配置AI模型，请先填写并保存。');}).catch(error => status(error.message));
})();
