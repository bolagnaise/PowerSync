"""One support card manages temporary sessions and reviewed ongoing permissions."""
from pathlib import Path
import subprocess


def test_support_card_ongoing_option_reviews_permissions_and_groups_revoke():
    frontend = Path(__file__).resolve().parents[1] / 'custom_components/power_sync/frontend'
    script = r'''
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
class Node {
  constructor(tag){this.tag=tag;this.children=[];this.style={};this.attributes={};this.value='';}
  append(child){this.children.push(child);}
  replaceChildren(){this.children=[];}
  all(){return this.children.flatMap(child=>[child,...child.all()]);}
  querySelectorAll(){return this.all();}
  setAttribute(key,value){this.attributes[key]=value;}
  focus(){this.focused=true;}
  select(){this.selected=true;}
  attachShadow(){return this.shadowRoot=new Node('shadow');}
  set innerHTML(value){throw Error('unsafe HTML');}
}
const registry=new Map(),calls=[];
const clipboard={writeText:async text=>{clipboard.text=text;}};
const context={HTMLElement:Node,document:{createElement:tag=>new Node(tag)},customElements:{get:key=>registry.get(key),define:(key,value)=>registry.set(key,value)},Date,JSON,Set,Promise,setTimeout,clearTimeout,navigator:{clipboard}};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1]+'/power-sync-support.js','utf8'),context);
(async()=>{
 const Card=registry.get('ps-support-card'),card=new Card();
 card._hass={user:{is_admin:false},callApi:()=>{throw Error('non-admin request');}};
 await card.load();assert.equal(card.shadowRoot.all().filter(node=>node.tag==='button').length,0);
 const scopes=['ha_read','optimizer_contribution'].map(kind=>({kind,processor:'<img onerror=bad()>',actor:'operator'}));
 const state={identity:{root:'root',public_key:'public-key'},grants:[]};
 let temporary={state:'closed'},failSupport=false,failOngoing=false,reviewFailure;
 card._hass={user:{is_admin:true},callApi:async(method,path,value)=>{
   calls.push({method,path,value});
   if(path==='power_sync/support'){
     if(failSupport)throw Error('session unavailable');
     if(value?.action==='revoke')temporary={state:'closed'};
     return value?temporary:{entries:[{entry_id:'entry-one',status:temporary}]};
   }
   assert.equal(path,'power_sync/diagnostics');
   if(failOngoing)throw Error('ongoing unavailable');
   if(value?.action==='review'){
     if(reviewFailure)throw {body:{error:'diagnostics_request_denied',reason:reviewFailure},message:'CANARY_PRIVATE_ERROR'};
     return {combined:true,challenge:'reviewed-both',descriptors:scopes.map(ceiling=>({ceiling,disclosure:'Signed <b>disclosure</b>'}))};
   }
   if(value?.action==='enrollment_proof'){assert.equal(value.code,'pse1.code');return {ticket:'123456789012345678',reply:'psp1.signed'};}
   if(value?.action==='confirm')state.grants=scopes.map((ceiling,index)=>({id:'grant-'+index,approval_set:'one-approval',ceiling,status:'connected'}));
   return state;
 }};
 await card.load();
 const nodes=()=>card.shadowRoot.all();
 const option=()=>nodes().find(node=>node.tag==='label'&&node.children.some(child=>child.textContent==='Allow ongoing support')).children[0];
 const button=text=>nodes().find(node=>node.tag==='button'&&node.textContent===text);
 const field=label=>nodes().find(node=>node.attributes['aria-label']===label);
 assert.equal(nodes().filter(node=>node.tag==='h3'&&node.textContent==='Support').length,1);
 assert.ok(button('Get pairing code'));assert.equal(option().checked,false);
 const before=calls.length;option().checked=true;option().onchange();
 assert.equal(calls.length,before,'changing access option never grants or revokes');
 assert.ok(!button('Get pairing code'),'one invitation workflow is visible');
 assert.ok(!nodes().some(node=>node.textContent==='No live access'),'temporary status cannot misrepresent ongoing access');
 assert.equal(nodes().filter(node=>node.attributes['aria-label']==='Support invitation').length,1);
 assert.ok(field('Support invitation').maxLength>=5500,'combined invitations fit');
 const identity=field('Setup identity');
 assert.ok(identity?.readOnly,'the public setup identity has a read-only text field');
 assert.deepEqual(JSON.parse(identity.value),state.identity);
 await button('Copy setup identity').onclick();
 assert.equal(clipboard.text,identity.value,'the whole setup identity is copied');
 clipboard.writeText=async()=>{throw Error('clipboard unavailable');};
 await button('Copy setup identity').onclick();
 assert.ok(identity.focused&&identity.selected,'clipboard failure selects the setup identity for manual copy');
 assert.equal(calls.length,before,'copying the identity makes no support requests');
 assert.ok(button('Create signed reply').disabled,'no sign-up code, nothing to sign');
 field('Support sign-up code').value='pse1.code';field('Support sign-up code').oninput();
 await button('Create signed reply').onclick();
 assert.equal(calls.at(-1).value.action,'enrollment_proof');
 assert.equal(field('Signed sign-up reply').value,'psp1.signed');
 assert.ok(nodes().some(node=>node.tag==='p'&&node.textContent.includes('ticket 123456789012345678')),'the ticket being confirmed is shown');
 assert.ok(state.grants.length===0,'signing a sign-up code grants nothing');
 calls.length=before;
 assert.ok(button('Review invitation').disabled);
 const enterInvitation=()=>{
   field('Support invitation').value='bundle';field('Support invitation').oninput();
   field('Authority public key').value='authority';field('Authority public key').oninput();
 };
 enterInvitation();assert.equal(button('Review invitation').disabled,false);
 for(const [reason,expected] of [
   ['invitation_identity_mismatch','different setup identity'],
   ['invitation_expired','expired'],
   ['invalid_authority_key','authority public key'],
   ['invitation_already_added','already saved'],
   ['revocation_pending','revocation'],
   ['CANARY_PRIVATE_ERROR','could not be confirmed'],
 ]){
   reviewFailure=reason;await button('Review invitation').onclick();
   assert.ok(nodes().some(node=>node.attributes.role==='alert'&&node.textContent.includes(expected)),reason);
   assert.ok(!nodes().some(node=>node.textContent?.includes('CANARY_PRIVATE_ERROR')));
   assert.ok(!button('Enable ongoing access'));assert.equal(state.grants.length,0);
 }
 reviewFailure=undefined;
 await button('Review invitation').onclick();
 assert.equal(calls.filter(call=>call.value?.action==='confirm').length,0,'review alone grants nothing');
 assert.ok(nodes().some(node=>node.textContent==='Signed <b>disclosure</b>'),'disclosures use inert text');
 assert.ok(nodes().some(node=>node.textContent==='Connected application: <img onerror=bad()>'));
 assert.equal(button('Enable ongoing access').disabled,true,'explicit consent required');
 reviewFailure='invitation_expired';await button('Review invitation').onclick();
 assert.ok(!button('Enable ongoing access'),'a failed review cannot leave an older approval form');
 reviewFailure=undefined;await button('Review invitation').onclick();
 // A changed invitation cannot reuse a previously checked approval.
 field('Support invitation').value='changed';field('Support invitation').oninput();
 assert.ok(!button('Enable ongoing access'));
 await button('Review invitation').onclick();
 const consent=nodes().find(node=>node.tag==='label'&&node.children.some(child=>child.textContent?.startsWith('I reviewed'))).children[0];
 consent.checked=true;consent.onchange();assert.equal(button('Enable ongoing access').disabled,false);
 await card.load(true);assert.ok(nodes().includes(consent),'unchanged background status preserves reviewed consent');
 await button('Enable ongoing access').onclick();
 const confirms=calls.filter(call=>call.value?.action==='confirm');
 assert.equal(confirms.length,1);assert.equal(confirms[0].path,'power_sync/diagnostics');
 assert.equal(confirms[0].value.challenge,'reviewed-both');
 assert.equal(nodes().filter(node=>node.textContent==='Revoke ongoing access').length,1);
 await button('Revoke ongoing access').onclick();
 const revokes=calls.filter(call=>call.value?.action==='revoke');
 assert.equal(revokes.length,1);assert.equal(revokes[0].value.grant,'grant-0');
 state.grants[1].status='connecting';await card.load();
 assert.ok(nodes().some(node=>node.textContent?.endsWith('Support and offline testing · connecting')),'partial connection is not complete');
 // Existing access stays manageable in either mode, including an active temporary session.
 temporary={state:'active',scope:{categories:['system'],history_start:1700000000,expires_at:1800000000}};
 await card.load();option().checked=false;option().onchange();
 assert.ok(button('Revoke ongoing access'));assert.ok(button('Stop support access'));
 await button('Stop support access').onclick();
 assert.equal(calls.filter(call=>call.path==='power_sync/support'&&call.value?.action==='revoke').length,1);
 // An unavailable ongoing service cannot break temporary support or local diagnostics.
 failOngoing=true;await card.load();assert.ok(button('Get pairing code'));assert.ok(button('Download local diagnostics'));
 option().checked=true;option().onchange();
 assert.ok(nodes().some(node=>node.attributes.role==='alert'&&node.textContent.includes('ongoing support status')));
 // Ongoing access is installation-wide and remains revocable if entry discovery fails.
 failOngoing=false;failSupport=true;card._entries=[];card._entry=undefined;await card.load();
 assert.equal(button('Revoke ongoing access').disabled,false);
 // Saved legacy diagnostics cards use this same implementation and discover existing grants.
 vm.runInContext(fs.readFileSync(process.argv[1]+'/power-sync-diagnostics.js','utf8').replace(/^import .*;\s*$/m,''),context);
 const Legacy=registry.get('ps-diagnostics-card'),legacy=new Legacy();assert.ok(legacy instanceof Card);
 failSupport=false;legacy._hass=card._hass;await legacy.load();
 assert.equal(legacy._ongoing,true);assert.ok(legacy.shadowRoot.all().some(node=>node.textContent==='Support'));
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
    subprocess.run(['node', '-e', script, str(frontend)], check=True, capture_output=True, text=True, timeout=20)


def test_dashboard_support_imports_follow_resource_version_across_upgrades():
    """An updated strategy must not reuse the previous release's cached card."""
    frontend = Path(__file__).resolve().parents[1] / 'custom_components/power_sync/frontend'
    script = r'''
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync(process.argv[1]+'/power-sync-strategy.js','utf8');
(async()=>{
 const cache=new Map();
 for(const version of ['old','new']){
  const requests=[];
  const registry=new Map();
  const context=vm.createContext({HTMLElement:class {},document:{},window:{},console,
   customElements:{get:name=>registry.get(name),define:(name,value)=>registry.set(name,value)}});
  const program=new vm.Script(source+`\nif (typeof _loadPowerSyncSupport === 'function') globalThis.loading = _loadPowerSyncSupport([{url:'/power_sync/frontend/power-sync-strategy.js?v=${version}'}]);`,{
   importModuleDynamically:async specifier=>{
    requests.push(specifier);
    const key=new URL(specifier,'https://ha.example/power_sync/frontend/power-sync-strategy.js?v='+version).href;
    if(!cache.has(key))cache.set(key,version);
    const module=new vm.SyntheticModule([],()=>{}, {context});
    await module.link(()=>{});await module.evaluate();return module;
   }
  });
  program.runInContext(context);await context.loading;
  await new Promise(resolve=>setImmediate(resolve));
  for(const name of ['power-sync-support.js','power-sync-diagnostics.js']){
   const matches=requests.filter(url=>url.split('?')[0].endsWith(name));
   assert.equal(matches.length,1,'load each support entry once');
   const url=new URL(matches[0],'https://ha.example');
   assert.equal(url.searchParams.get('v'),version,'support follows the registered release');
   assert.equal(cache.get(url.href),version,'new browser load cannot reuse previous release');
  }
 }
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
    subprocess.run(['node', '--experimental-vm-modules', '-e', script, str(frontend)],
                   check=True, capture_output=True, text=True, timeout=20)
