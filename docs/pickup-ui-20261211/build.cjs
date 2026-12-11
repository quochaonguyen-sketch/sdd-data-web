const fs=require('node:fs'),path=require('node:path'),crypto=require('node:crypto'),{spawnSync}=require('node:child_process');
const stage='C:/Users/SPXVN19681/AppData/Local/Temp/sdd-pickup-ui-20261211',folder=__dirname;
process.chdir(stage);
const hash=b=>crypto.createHash('sha256').update(b).digest('hex');
function sourceFiles(){const old=JSON.parse(fs.readFileSync(folder+'/staging-inputs.json')).files.map(r=>r.path);const added=['lib/data-sources/pickup-sync.ts','lib/data-sources/pickup-sync-server.ts','release/pickup-sync-overlays.json'];return [...new Set([...old,...added])].filter(f=>f!=='next-env.d.ts').sort().map(file=>({path:file,sha256:hash(fs.readFileSync(file))}));}
const before=sourceFiles();fs.writeFileSync(folder+'/build-source-manifest.json',JSON.stringify(before,null,2));
require(stage+'/scripts/verify-production-provenance.cjs').verifyProductionProvenance();
const allowed=['PATH','Path','SystemRoot','SYSTEMROOT','ComSpec','TEMP','TMP','USERPROFILE','LOCALAPPDATA','APPDATA','HOMEDRIVE','HOMEPATH','NUMBER_OF_PROCESSORS','PROCESSOR_ARCHITECTURE','OS','PATHEXT','CI'];
const env=Object.fromEntries(Object.entries(process.env).filter(([k])=>allowed.includes(k)));
env.NEXT_PUBLIC_SUPABASE_URL=process.env.NEXT_PUBLIC_SUPABASE_URL;env.NEXT_PUBLIC_SUPABASE_ANON_KEY=process.env.NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY||process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;env.NEXT_TELEMETRY_DISABLED='1';
const r=spawnSync(process.execPath,['scripts/build-cloudflare.mjs'],{env,stdio:'inherit',windowsHide:true});if(r.status!==0)process.exit(r.status||1);
if(JSON.stringify(before)!==JSON.stringify(sourceFiles()))throw Error('BUILD_SOURCE_CHANGED');
const merge=spawnSync('C:/code/sdd-web-data/.venv/Scripts/python.exe',['-X','utf8',folder+'/merge-assets.py'],{stdio:'inherit',windowsHide:true});if(merge.status!==0)process.exit(merge.status||1);
const files=[];function walk(dir){for(const entry of fs.readdirSync(dir,{withFileTypes:true})){const f=path.join(dir,entry.name);if(entry.isDirectory())walk(f);else if(entry.isFile()){const bytes=fs.readFileSync(f);for(const name of ['SUPABASE_SERVICE_ROLE_KEY','DATABASE_URL','DIRECT_URL'])if(process.env[name]&&bytes.includes(Buffer.from(process.env[name])))throw Error('SECRET_EMBEDDED');files.push({path:path.relative(stage,f).replaceAll('\\','/'),sha256:hash(bytes)});}}}walk('.open-next');
const out={built_at:new Date().toISOString(),stage,parent_version:'52daa5ad-6f16-432d-a520-81a0c89517a7',source_digest:hash(JSON.stringify(before)),artifact_digest:hash(JSON.stringify(files)),build_id:fs.readFileSync('.next/BUILD_ID','utf8').trim(),public_build_inputs_only:true,service_key_scan_passed:true,files};fs.writeFileSync(folder+'/build-artifact.json',JSON.stringify(out,null,2));console.log(JSON.stringify({...out,files:files.length}));
