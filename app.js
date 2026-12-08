'use strict';
const get=id=>document.getElementById(id), buttons=[...document.querySelectorAll('[data-filter]')];
const wording={candidate:'Backup candidate',verified:'Replacement found',unknown:'Needs a check'};
let filter='all', page=0, files=[], pageSize=16;
const size=n=>n==null?'—':new Intl.NumberFormat(undefined,{maximumFractionDigits:1}).format(n/(1024**(n>=1024**4?4:3)))+(n>=1024**4?' TB':' GB');
const count=n=>n.toLocaleString();
function cell(row,value,cls){const el=row.insertCell();el.textContent=value;if(cls)el.className=cls;return el;}
function render(){
 const q=get('query').value.trim().toLocaleLowerCase(), selected=files.filter(f=>(filter==='all'||f.status===filter)&&[f.title,f.episode,f.library].some(x=>String(x||'').toLocaleLowerCase().includes(q)));
 const out=get('rows');out.replaceChildren();
 if(!selected.length){const e=cell(out.insertRow(),files.length?'No files match this view.':'No media has been catalogued yet.','empty');e.colSpan=5;}
 for(const f of selected.slice(page*pageSize,(page+1)*pageSize)){
  const row=out.insertRow(),label=cell(row,f.title||'Untitled','itemtitle');
  if(f.episode){const sub=document.createElement('small');sub.textContent=f.episode;sub.className='sub';label.append(sub);}
  cell(row,f.library||'—');const state=document.createElement('span');state.className='badge '+(wording[f.status]?f.status:'unknown');state.textContent=wording[f.status]||wording.unknown;cell(row,'').append(state);
  cell(row,f.reason||'Not checked');cell(row,size(f.bytes));
 }
 get('rowscount').textContent=selected.length?count(page*pageSize+1)+'–'+count(Math.min((page+1)*pageSize,selected.length))+' of '+count(selected.length)+' files':'0 files';
 get('previous').disabled=page===0;get('next').disabled=(page+1)*pageSize>=selected.length;
}
for(const b of buttons)b.onclick=()=>{filter=b.dataset.filter;page=0;for(const x of buttons){x.classList.toggle('active',x===b);x.setAttribute('aria-pressed',String(x===b));}get('viewtitle').textContent=b.querySelector('span').textContent;render();};
get('query').oninput=()=>{page=0;render();};get('previous').onclick=()=>{if(page){page--;render();}};get('next').onclick=()=>{if(!get('next').disabled){page++;render();}};
function show(report){
 files=Array.isArray(report.files)?report.files:[];
 const found=files.filter(f=>f.status==='verified'), candidate=files.filter(f=>f.status==='candidate');
 const matching=candidate.filter(f=>typeof f.bytes==='number');
 get('bytes').textContent=report.cataloguedAt?size(matching.reduce((a,f)=>a+f.bytes,0)):'—';
 get('candidates').textContent=report.cataloguedAt?count(candidate.length)+' files'+(matching.length<candidate.length?' · known sizes only':''):'No catalogue yet';
 get('available').textContent=report.cataloguedAt?count(found.length):'—';get('unknown').textContent=report.cataloguedAt?count(files.length-found.length-candidate.length):'—';
 get('freshness').textContent=report.sample?'Demo data · no NAS scan':report.error?'Last scan incomplete · showing retained results':report.cataloguedAt?'Catalogue refreshed '+new Date(report.cataloguedAt).toLocaleString():'Waiting for first catalogue';render();
}
const demo=document.getElementById('demo-data');
if(demo)show(JSON.parse(demo.textContent));else fetch('/api/report',{cache:'no-store'}).then(r=>{if(!r.ok)throw Error();return r.json();}).then(show).catch(()=>show({error:true}));
