#!/usr/bin/env python3
"""Check actual startup fragments with small table stubs and independent oracles.

Only the startup prefix is needed: no compiler build or huge table allocation is
required to test signed-displacement and page-rounding boundaries.
"""
import argparse
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[2]
GENERATOR = r'''namespace Mgnc;
use Mgnc\Data\{Paged,empty,push,lookup,Diagnostic,Span,number};
use Mgnc\Machine\{Code,Record,flush};
use Mgnc\WholeNativeData\{Native,Layouts};
use Mgnc\WholeNativeStartup\{entryStack,acquireContext,contextBytes};
use Mgnc\SuiteStartup\{emit as testing};
use Mgnc\SuitePlan\{Suite,Mode};
use Mgnc\WholeContextCheck\{verifyMode};
use Mgnc\SiteProbe\{startupSites};
use Mgnc\IntMap\{Map,create,put};
use Mgnc\SuiteStartup\{startupProbe};
use Mgnc\WholeInteger\{emit as integers};
use Mgnc\WholeHelpers\{Helper,registry,contains};
use Mgnc\WholeChecks\{require};
use Std\Io\{writeStdout};
let span:Span=Span{start:0,end:0,line:1,column:1};
let table:Function(Int):Paged<Int>=function(count:Int):Paged<Int>{Paged<Int>{pages:List<List<Int>>[],groups:List<List<List<Int>>>[],group:List<List<Int>>[],tail:List<Int>[],count:count}};
let plan:Function(Int,Int,Int):Native=function(globals:Int,modules:Int,revision:Int):Native{Native{abiRevision:revision,globals:table(globals),moduleCount:modules,layouts:Layouts{descriptors:empty<Int>()},literals:empty<Int>()}};
let rejected:Function(Result<Unit,Diagnostic>):Bool=function(result:Result<Unit,Diagnostic>):Bool{branch on result{Result<Unit,Diagnostic>::Err(error:Diagnostic)=>true,Result<Unit,Diagnostic>::Ok(value:Unit)=>false}};
let badSize:Function(Int,Int,Int):Bool=function(g:Int,m:Int,e:Int):Bool{branch on contextBytes(g,m,e){Result<Int,Diagnostic>::Err(error:Diagnostic)=>true,Result<Int,Diagnostic>::Ok(size:Int)=>false}};
let change:Function(Code,Int,Int,Int):Code=function(code:Code,site:Int,value:Int,target:Int):Code{var records:Paged<Record>=empty<Record>();var i:Int=0;loop over(code->records->pages->append(code->records->tail) as page:List<Record>){loop over(page as record:Record){records=push<Record>(records,branch when{i==site=>Record{kind:record->kind,bytes:record->bytes,value:value,target:target},else=>record});i=i+1;};};Code{records:records,nextLabel:code->nextLabel,pending:List<Int>[]}};
let checked:Function(Native,Code,Int):Result<Unit,Diagnostic>=function(native:Native,code:Code,mode:Int):Result<Unit,Diagnostic>{verifyMode(native,code,branch when{mode==2=>Mode::Testing(Suite{entries:table(1)}),mode==1=>Mode::Application,else=>Mode::Ordinary})};
let exercise:Function(Int,Int,Int):Result<Unit,Diagnostic>=function(globals:Int,modules:Int,mode:Int):Result<Unit,Diagnostic>{
 let p:Native=plan(globals,modules,4);let initial:Code=Code{records:empty<Record>(),nextLabel:256,pending:List<Int>[]};
 let code:Code=flush(try branch when{mode==2=>testing(initial,p,Suite{entries:table(1)}),else=>acquireContext(entryStack(initial,mode==1),p,0,1)});
 try checked(p,code,mode);try require(rejected(checked(plan(globals,modules,3),code,mode)),span,"old plan revision rejected");
 var site:Int=0;loop while(site<code->records->count){let record:Record=try lookup<Record>(code->records,site);branch when{record->kind==5&&record->target==176=>{break;},else=>unit};site=site+1;};
 loop over(List<Int>[-8,2,12,18] as position:Int){let record:Record=try lookup<Record>(code->records,site+position);try require(rejected(checked(p,change(code,site+position,record->value-16,record->target),mode)),span,"context mutant rejected");};
 try require(rejected(checked(p,change(code,site,0,128),mode)),span,"missing ABI identifier rejected");
 // Every fixed-context store must retain its exact ABI displacement. In
 // particular, globalMask must never overwrite either integer scratch word.
 loop over(List<Int>[17,-1,5,7,9,11,13,15,19,21,23] as position:Int){
  let record:Record=try lookup<Record>(code->records,site+position);
  loop over(List<Int>[256,264] as scratch:Int){try require(rejected(checked(p,change(code,site+position,scratch,record->target),mode)),span,"startup context store redirected to scratch "+number(scratch));};
 };
 loop over(List<Int>[4,8,16] as position:Int){let record:Record=try lookup<Record>(code->records,site+position);try require(rejected(checked(p,change(code,site+position,record->value,record->target+1),mode)),span,"startup table reference target");};
 loop over(List<Int>[26,32] as position:Int){let record:Record=try lookup<Record>(code->records,site+position);loop over(List<Int>[256,264] as scratch:Int){try require(rejected(checked(p,change(code,site+position,scratch,record->target),mode)),span,"startup signal buffer overlaps scratch");};};
 branch when{mode==2=>{let record:Record=try lookup<Record>(code->records,site+37);try require(rejected(checked(p,change(code,site+37,256,record->target),mode)),span,"suite scratch overlap rejected");},else=>unit};
 Result<Unit,Diagnostic>::Ok(unit)
};
// Check the emitted references against the actual registry before self-hosting.
let integerEdges:Function():Result<Unit,Diagnostic>=function():Result<Unit,Diagnostic>{
 let helpers:List<Helper>=registry(List<Int>[]);
 let code:Code=flush(integers(Code{records:empty<Record>(),nextLabel:256,pending:List<Int>[]}));
 var dependencies:List<Int>=List<Int>[];var entries:Int=0;var internal:Bool=false;
 loop over(code->records->pages->append(code->records->tail) as page:List<Record>){loop over(page as record:Record){
  branch when{record->kind==1=>{
   dependencies=List<Int>[];
   loop over(helpers as helper:Helper){branch when{helper->id==record->target=>{dependencies=helper->dependencies;entries=entries+1;},else=>unit};};
  },record->kind==2=>{
   try require(contains(dependencies,record->target),span,"missing integer helper dependency");
   internal=internal||record->target==2;
  },else=>unit};
 };};
 try require(entries==11&&internal,span,"integer entries and internal failure edge");
 Result<Unit,Diagnostic>::Ok(unit)
};
// Move complete pairs without changing the order, count or value of the writes.
let startupOrder:Function():Result<Unit,Diagnostic>=function():Result<Unit,Diagnostic>{
 let native:Native=plan(1,0,4);let suite:Suite=Suite{entries:table(1)};
 loop over(List<Int>[0,1,2,3,4] as mutation:Int){
  let code:Code=flush(try startupProbe(Code{records:empty<Record>(),nextLabel:256,pending:List<Int>[]},native,suite,mutation));
  let labels:Map=try put(create(),131,code->records->count-1);
  let result:Result<Unit,Diagnostic>=startupSites(native,code,labels,suite,span);
  branch when{mutation==0=>{
   try result;
   // Corrupt each NO_SITE before context acquisition, preserving the other event.
   var found:Int=0;var i:Int=1;
   loop while(i<code->records->count){
    let word:Record=try lookup<Record>(code->records,i);
    let prior:Record=try lookup<Record>(code->records,i-1);
    branch when{word->kind==3&&word->value==24&&prior->kind==4&&prior->value== -1=>{
     try require(rejected(startupSites(native,change(code,i-1,0,0),labels,suite,span)),span,"stack position value "+number(found));
     try require(rejected(startupSites(native,change(code,i,16,0),labels,suite,span)),span,"stack position destination "+number(found));
     let tag:Int=branch when{found==0=>i+2,else=>i+4};
     try require(rejected(startupSites(native,change(code,tag+12,16,0),labels,suite,span)),span,"stack position read "+number(found));
     try require(rejected(startupSites(native,change(code,tag+13,24,0),labels,suite,span)),span,"stack event field "+number(found));
     found=found+1;
    },else=>unit};i=i+1;
   };
   try require(found==2,span,"ready and initialization stack sites");
  },else=>{try require(rejected(result),span,"misplaced startup position pair "+number(mutation));}};
 };
 Result<Unit,Diagnostic>::Ok(unit)
};
let test:Function():Result<Unit,Diagnostic>=function():Result<Unit,Diagnostic>{
 try startupOrder();
 try integerEdges();
 loop over(List<Int>[0,1,2] as mode:Int){let boundary:Int=branch when{mode==2=>474,else=>478};loop over(List<Int>[boundary-1,boundary,boundary+1] as count:Int){
  let expected:Int=branch when{count<=boundary=>4096,else=>8192};let extra:Int=branch when{mode==2=>32,else=>0};
  try require((try contextBytes(count,0,extra))==expected&&(try contextBytes(0,count,extra))==expected,span,"page boundary extent");
  try exercise(count,0,mode);try exercise(0,count,mode);try exercise(count/2,count-count/2,mode);
 };};
 try require((try contextBytes(268435421,1,0))==2147483648&&(try contextBytes(0,268435418,32))==2147483648,span,"last signed displacement");
 try require(badSize(268435422,0,0)&&badSize(0,268435423,0)&&badSize(0,268435419,32)&&badSize(-1,0,0)&&badSize(0,-1,0)&&badSize(0,0,8)&&badSize(0,0,-8),span,"invalid context extent");
 try exercise(268435421,1,0);try exercise(0,268435418,2);
 discard writeStdout("V201_CONTEXT_OK startup=29 site-mutants=12 modes=3 page-boundaries=18 mutants=1025 extent=9\n");Result<Unit,Diagnostic>::Ok(unit)
};
let main:Function(List<String>):Int=function(args:List<String>):Int{branch on test(){Result<Unit,Diagnostic>::Ok(value:Unit)=>0,Result<Unit,Diagnostic>::Err(error:Diagnostic)=>{discard writeStdout(error->message+"\n");1}}};
'''


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--seed', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    src = out / 'src'
    src.mkdir()
    (out / 'mognitio.toml').write_text('[project]\nname = "contextprobe"\nroot_namespace = "Mgnc"\n')
    (src / 'contextprobe.mgn').write_text(GENERATOR)
    originals = ROOT / 'compiler/mgnc/src'
    native = (originals / 'WholeNativeStartup/startup.mgn').read_text()
    startup = native[native.index('public let entryStack:'):native.index('public let standardValues:')]
    suite = (originals / 'SuiteStartup/startup.mgn').read_text()
    suite = suite[suite.index('public let emit:'):suite.index(' code=immediate(code,0,0);code=push(code,0);')]
    checks = (originals / 'WholeChecks/checks.mgn').read_text()
    checks = checks[checks.index('public let require:'):checks.index('public let integers:')]
    sites = (originals / 'WholeSiteMachine/sites.mgn').read_text()
    site_checks = (sites[sites.index('let same:'):sites.index('public let bounds:')] +
                   sites[sites.index('let stackEvent:'):sites.index('public let verify:')])
    # Exercise actual context acquisition, frame, standard allocation and event opcodes.
    standard = next(line for line in native.splitlines() if 'code=jump(code,List<Int>[232],allocateLabel)' in line
                    and 'code=symbol(code,2,number)' in line)
    sample = suite.replace('let emit:', 'let startupProbe:').replace('Code,Native,Suite)', 'Code,Native,Suite,Int)').replace(
        'suite:Suite)', 'suite:Suite,mutation:Int)')
    overrides = {
        'WholeNativeStartup': r'''namespace Mgnc\WholeNativeStartup;
use Mgnc\Data\{Diagnostic,Span};use Mgnc\Machine\{Code,label,jump,raw};use Mgnc\WholeNativeData\{Native,abiRevisionLabel,descriptorTableLabel,staticTableLabel,globalRootsLabel};use Mgnc\WholeChecks\{require};use Mgnc\WholeX64\{mov,constant,immediate,store,load,symbol,address,alu};use Mgnc\WholeABI\{revision as runtimeRevision,contextSize,descriptorTable,descriptorCount,staticTable,staticCount,globalBase,globalCount,globalMask};
''' + startup,
        'SuiteStartup': r'''namespace Mgnc\SuiteStartup;
use Mgnc\Data\{Diagnostic};use Mgnc\Machine\{Code,label,jump,fresh,raw};use Mgnc\WholeX64\{constant,mov,immediate,store,load,symbol,alu};use Mgnc\WholeNativeData\{Native};use Mgnc\SuitePlan\{Suite};use Mgnc\WholeNativeStartup\{entryStack,acquireContext};use Mgnc\SuiteMachine\{offset,selectCase,stop,event};
''' + suite + ' Result<Code,Diagnostic>::Ok(code)\n};\n',
        'WholeNativeData': r'''namespace Mgnc\WholeNativeData;
use Mgnc\Data\{Paged};public type Layouts=product{descriptors:Paged<Int>;};public type Native=product{abiRevision:Int;globals:Paged<Int>;moduleCount:Int;layouts:Layouts;literals:Paged<Int>;};
''' + '\n'.join(line for line in (originals / 'WholeNativeData/data.mgn').read_text().splitlines() if line.startswith('public let ')),
        'SuitePlan': r'''namespace Mgnc\SuitePlan;use Mgnc\Data\{Paged};public type Suite=product{entries:Paged<Int>;};public type Mode=sum{Ordinary;Application;Testing(Suite);};''',
        'WholeChecks': r'''namespace Mgnc\WholeChecks;use Mgnc\Data\{Diagnostic,Span,problem};''' + checks,
    }
    overrides['SiteProbe'] = r'''namespace Mgnc\SiteProbe;
use Mgnc\Data\{Diagnostic,Span,lookup};use Mgnc\WholeChecks\{require};use Mgnc\Machine\{Code,Record};use Mgnc\IntMap\{Map,get};use Mgnc\Tables\{atList};use Mgnc\WholeNativeData\{Native};use Mgnc\SuitePlan\{Suite};
''' + site_checks.replace('let startupSites:', 'public let startupSites:')
    overrides['SuiteStartup'] = overrides['SuiteStartup'].replace(
        'public let emit:', r'''use Mgnc\WholeFrame\{begin};use Mgnc\WholeFrameData\{Frame,Point};use Mgnc\Data\{empty};use Std\Numeric\{Bits};
use Mgnc\WholeX64\{push};use Mgnc\WholeABI\{allocateLabel,globalBase};use Mgnc\SuiteMachine\{position};
public let emit:''') + sample + r'''
 code=immediate(code,0,0);code=push(code,0);
 let frame:Frame=Frame{slots:3,outgoing:8,extent:160,entry:List<Bits<64>>[Bits<64>{1}],points:empty<Point>()};
 code=try begin(code,frame,List<Int>[],List<Int>[],131);
 let number:Int=73;let descriptor:Int=1;let globalId:Int=0;
 branch when{mutation!=2=>{code=position(code,base,-2);},else=>unit};
 branch when{mutation==1=>{code=position(code,base,-1);},else=>unit};
 ''' + standard + r'''
 branch when{mutation==2=>{code=position(code,base,-2);},else=>unit};
 branch when{mutation!=1=>{code=position(code,base,-1);},else=>unit};
 code=load(code,0,15,base);
 branch when{mutation!=3=>{code=position(code,base,-1);},else=>unit};
 code=immediate(code,0,2);code=store(code,15,base+16,0);
 branch when{mutation==3=>{code=position(code,base,-1);},else=>unit};
 code=event(code,base,2,0);
 branch when{mutation==4=>{code=position(code,base,-1);},else=>unit};
 code=label(code,code->nextLabel);code=fresh(code,1);
 branch when{mutation!=4=>{code=position(code,base,-1);},else=>unit};
 code=event(code,base,3,0);code=stop(code,0);code=label(code,131);
 Result<Code,Diagnostic>::Ok(code)
};
'''
    pending = re.findall(r'use Mgnc\\(\w+)\\', GENERATOR)
    seen = set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        texts = {'probe.mgn': overrides[name]} if name in overrides else {
            p.name: p.read_text() for p in (originals / name).glob('*.mgn')}
        assert texts, name
        target = src / name
        target.mkdir()
        for filename, text in texts.items():
            (target / filename).write_text(text)
            pending.extend(re.findall(r'use Mgnc\\(\w+)\\', text))
    for name, command in (
        ('build', [str(args.seed.resolve()), 'build', str(out / 'mognitio.toml'), '-o', str(out / 'probe')]),
        ('run', [str(out / 'probe')]),
    ):
        result = subprocess.run(command, capture_output=True, timeout=300)
        (out / (name + '.stdout')).write_bytes(result.stdout)
        (out / (name + '.stderr')).write_bytes(result.stderr)
        assert result.returncode == 0 and not result.stderr, (name, result.returncode, result.stdout, result.stderr)
    print((out / 'run.stdout').read_text(), end='')


if __name__ == '__main__':
    main()
