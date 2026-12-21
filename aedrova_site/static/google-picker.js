(()=>{
const body=document.body, workspace=body.dataset.workspace, folderMode=body.dataset.mode==='folder';
const status=document.getElementById('picker-status');
const MIMES='application/vnd.google-apps.document,application/vnd.google-apps.presentation,application/vnd.google-apps.spreadsheet';
let csrf='';
function say(text){status.textContent=text;}
async function api(path,payload){
  const response=await fetch(path,{credentials:'same-origin',method:payload===undefined?'GET':'POST',
    headers:payload===undefined?{}:{'Content-Type':'application/json','X-CSRF-Token':csrf},
    body:payload===undefined?undefined:JSON.stringify({workspace,...payload})});
  let data={};try{data=await response.json();}catch{}
  if(!response.ok)throw new Error(data.error||'Could not complete this request. Try again.');
  return data;
}
function load(name){return new Promise((resolve,reject)=>gapi.load(name,{callback:resolve,onerror:reject}));}
async function open(){
  try{
    csrf=(await api('/api/session')).csrf;
    const grant=await api('/api/buds/google/picker/token',{});
    await load('picker');
    const view=new google.picker.DocsView(folderMode?google.picker.ViewId.FOLDERS:google.picker.ViewId.DOCS);
    if(folderMode){view.setSelectFolderEnabled(true).setMimeTypes('application/vnd.google-apps.folder');}
    else{view.setMimeTypes(MIMES);}
    const builder=new google.picker.PickerBuilder().addView(view).setOAuthToken(grant.token)
      .setDeveloperKey(grant.api_key).setAppId(grant.app_id)
      .setCallback(async data=>{
        if(data.action!==google.picker.Action.PICKED)return;
        try{
          if(folderMode){const f=await api('/api/buds/google/folder',{folder_id:data.docs[0].id});say('Folder set to '+f.name+'. You can close this page.');}
          else{const r=await api('/api/buds/google/files',{ids:data.docs.map(d=>d.id)});const n=r.added.length;say((n===1?'Added 1 file.':'Added '+n+' files.')+' You can close this page.');}
        }catch(error){say(error.message);}
      });
    if(!folderMode)builder.enableFeature(google.picker.Feature.MULTISELECT_ENABLED);
    builder.build().setVisible(true);
  }catch(error){say(error.message||'Google could not be reached. Try again shortly.');}
}
const create=document.getElementById('create-folder');
if(create)create.addEventListener('click',async()=>{
  try{if(!csrf)csrf=(await api('/api/session')).csrf;const f=await api('/api/buds/google/folder/create',{});say('Folder '+f.name+' created. You can close this page.');}
  catch(error){say(error.message);}
});
const script=document.createElement('script');
script.src='https://apis.google.com/js/api.js';script.onload=open;
script.onerror=()=>say('Google could not be reached. Try again shortly.');
document.head.appendChild(script);
})();
