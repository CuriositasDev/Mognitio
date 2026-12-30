#!/usr/bin/env python3
"""Exercise the planner and verifier with minimal semantic and concrete tables.

The oracle enumerates permutations, independent of the compiler's graph walk.
Run with --seed /path/to/mgn --output /path/to/new-directory.
"""
import argparse
from itertools import permutations
from pathlib import Path
import shutil
import subprocess


SRC = Path(__file__).resolve().parents[2] / "compiler/mgnc/src"


def examples():
    vertices = range(4)
    arcs = list(permutations(vertices, 2))
    orders = list(permutations(vertices))
    for mask in range(1 << len(arcs)):
        edges = [(a, b) for i, (a, b) in enumerate(arcs) if mask & (1 << i)]
        if not any(all(p.index(a) > p.index(b) for a, b in edges) for p in orders):
            continue
        for root in vertices:
            closure = {root}
            for _ in vertices:
                closure.update(b for a, b in edges if a in closure)
            first = next(p for p in permutations(sorted(closure))
                         if all(p.index(a) > p.index(b) for a, b in edges if a in closure))
            yield "".join("1" if arc in edges else "0" for arc in arcs) + "".join(map(str, first))


DRIVER = r'''namespace Mgnc;
use Mgnc\Data\{Paged,Diagnostic,Span,empty,push};
use Mgnc\Tables\{atList};
use Mgnc\Syntax\{Parent};
use Mgnc\SemanticData\{Introduction,Declaration,Module,Headers};
use Mgnc\WholeConcrete\{Plan,Instance,Key,Body,Types};
use Mgnc\WholeEntryPlan\{forModule,Initialization};
use Mgnc\WholeNativeData\{Native};
use Mgnc\WholeNativeCheck\{verifyInitialization};
use Mgnc\WholeChecks\{require,integers};
use Std\Io\{writeStdout};
let span:Span=Span{start:0,end:0,line:1,column:1};
let fixture:Function(List<String>):Result<Native,Diagnostic>=function(bits:List<String>):Result<Native,Diagnostic>{
 var modules:Paged<Module>=empty<Module>();var declarations:Paged<Declaration>=empty<Declaration>();
 var names:Paged<Introduction>=empty<Introduction>();var fileNames:Paged<List<Int>>=empty<List<Int>>();
 var bit:Int=0;
 // File 3 has no runtime binding. File 4 stands in for the standard catalog.
 loop over(List<Int>[0,1,2,3,4] as file:Int){
  modules=push<Module>(modules,Module{declarations:List<Int>[file],standard:file==4});
  declarations=push<Declaration>(declarations,Declaration{file:file,kind:branch when{file==3=>1,else=>4}});
  var ids:List<Int>=List<Int>[names->count];
  names=push<Introduction>(names,Introduction{file:file,declaration:file,imported:false});
  branch when{file<4=>{
   loop over(List<Int>[0,1,2,3,4] as target:Int){
    branch when{file==target=>{continue;},else=>unit};
    branch when{target==4||(try atList<String>(bits,bit))=="1"=>{
     ids=ids->append(names->count);
     names=push<Introduction>(names,Introduction{file:file,declaration:target,imported:true});
    },else=>unit};
    branch when{target<4=>{bit=bit+1;},else=>unit};
   };
  },else=>unit};
  fileNames=push<List<Int>>(fileNames,ids);
 };
 let headers:Headers=Headers{modules:modules,declarations:declarations,names:names,fileNames:fileNames};
 var instances:Paged<Instance>=empty<Instance>();
 // Bodies, declaration order and the initializer list all differ. The last
 // instance is a function body sharing a declaration with an initializer.
 loop over(List<Int>[2,1,0,0] as id:Int){
  let owner:Parent=branch when{instances->count==3=>Parent::Some(0),else=>Parent::None};
  let body:Body=Body{functionOwner:owner,declaration:Parent::Some(id)};
  instances=push<Instance>(instances,Instance{body:body,key:Key{bindings:List<Int>[]}});
 };
 let plan:Plan=Plan{types:Types{headers:headers},instances:instances,initializers:List<Int>[1,0,2]};
 Result<Native,Diagnostic>::Ok(Native{concrete:plan})
};
let rejected:Function(Native,List<Int>,List<Int>):Bool=function(plan:Native,files:List<Int>,cells:List<Int>):Bool{
 branch on verifyInitialization(plan,3,files,cells){
  Result<Unit,Diagnostic>::Ok(u:Unit)=>false,Result<Unit,Diagnostic>::Err(d:Diagnostic)=>true
 }
};
let check:Function(String):Result<Unit,Diagnostic>=function(arg:String):Result<Unit,Diagnostic>{
 let values:List<String>=arg->scalars();let plan:Native=try fixture(values);
 var root:Int= -1;var start:Int=12;var bindings:List<Int>=List<Int>[];var files:List<Int>=List<Int>[];
 loop while(start<values->length()){
  let c:String=try atList<String>(values,start);
  root=branch when{c=="0"=>0,c=="1"=>1,c=="2"=>2,else=>3};
  files=files->append(root);
  branch when{root<3=>{bindings=bindings->append(2-root);},else=>unit};start=start+1;
 };
 let result:Initialization=try forModule(plan->concrete,root,span);
 try require(integers(files,result->modules)&&integers(bindings,result->initializers),span,"unexpected plan");
 try verifyInitialization(plan,root,files,bindings);
 try verifyInitialization(plan,root,result->modules,result->initializers);
 Result<Unit,Diagnostic>::Ok(unit)
};
let exercise:Function(List<String>):Result<Unit,Diagnostic>=function(args:List<String>):Result<Unit,Diagnostic>{
 loop over(args as arg:String){try check(arg);};
 // File 3 imports 0 and 1. File 0 imports 2. Only 1,2,0,3 is canonical.
 let plan:Native=try fixture("010000000110"->scalars());
 let files:List<Int>=List<Int>[1,2,0,3];let cells:List<Int>=List<Int>[1,0,2];
 try verifyInitialization(plan,3,files,cells);
 try require(rejected(plan,List<Int>[2,0,1,3],List<Int>[0,2,1]),span,"accepted DFS order");
 try require(rejected(plan,List<Int>[0,1,2,3],List<Int>[2,1,0]),span,"accepted early user");
 try require(rejected(plan,List<Int>[1,0,3],List<Int>[1,2]),span,"accepted missing dependency");
 try require(rejected(plan,files->append(3),cells),span,"accepted repeated file");
 try require(rejected(plan,files->append(4),cells),span,"accepted catalog file");
 try require(rejected(plan,List<Int>[1,2,0],cells),span,"accepted missing root");
 try require(rejected(plan,files,List<Int>[0,1,2]),span,"accepted misplaced initializer");
 try require(rejected(plan,files,List<Int>[1,0,3]),span,"accepted function body");
 try require(rejected(plan,files,List<Int>[1,0]),span,"accepted missing initializer");
 try require(rejected(plan,files,cells->append(2)),span,"accepted extra initializer");
 let isolated:Native=try fixture("000000000000"->scalars());
 try require(rejected(isolated,List<Int>[0,3],List<Int>[2]),span,"accepted unreachable file");
 Result<Unit,Diagnostic>::Ok(unit)
};
let main:Function(List<String>):Int=function(args:List<String>):Int{
 branch on exercise(args){
  Result<Unit,Diagnostic>::Ok(u:Unit)=>0,
  Result<Unit,Diagnostic>::Err(d:Diagnostic)=>{discard writeStdout(d->message);1}
 }
};
'''


def probe_sources():
    checks = (SRC / "WholeChecks/checks.mgn").read_text()
    verify = (SRC / "WholeNativeCheck/verify.mgn").read_text()
    return {
        "Syntax": "public type Parent=sum{None;Some(Int);};",
        "SemanticData": r'''use Mgnc\Data\{Paged};
public type Introduction=product{file:Int;declaration:Int;imported:Bool;};
public type Declaration=product{file:Int;kind:Int;};
public type Module=product{standard:Bool;declarations:List<Int>;};
public type Headers=product{modules:Paged<Module>;declarations:Paged<Declaration>;names:Paged<Introduction>;fileNames:Paged<List<Int>>;};
''',
        "WholeConcrete": r'''use Mgnc\Data\{Paged};
use Mgnc\Syntax\{Parent};
use Mgnc\SemanticData\{Headers};
public type Types=product{headers:Headers;};
public type Key=product{bindings:List<Int>;};
public type Body=product{functionOwner:Parent;declaration:Parent;};
public type Instance=product{body:Body;key:Key;};
public type Plan=product{types:Types;instances:Paged<Instance>;initializers:List<Int>;};
''',
        "WholeNativeData": r'''use Mgnc\WholeConcrete\{Plan};public type Native=product{concrete:Plan;};''',
        "WholeChecks": (r'''use Mgnc\Data\{Span,Diagnostic,problem,Paged,empty,push,item};use Mgnc\Syntax\{Parent};
''' + checks[checks.index("public let require:"):checks.index("public let slotType:")]),
        "WholeNativeCheck": r'''use Mgnc\Data\{Span,Diagnostic,lookup};
use Mgnc\Syntax\{Parent};
use Mgnc\SemanticData\{Headers,Module,Declaration,Introduction};
use Mgnc\WholeConcrete\{Instance};
use Mgnc\WholeNativeData\{Native};
use Mgnc\WholeChecks\{require,present};
use Mgnc\IntMap\{Map,create,get,put};
use Mgnc\Tables\{atList};
''' + verify[verify.index("let verifyModules:"):verify.index("public let verify:Function")],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    src = out / "src"
    src.mkdir()
    (out / "mognitio.toml").write_text('[project]\nname="probe"\nroot_namespace="Mgnc"\n')
    (src / "probe.mgn").write_text(DRIVER)
    for module in ("Data", "IntMap", "Tables", "WholeEntryPlan"):
        shutil.copytree(SRC / module, src / module)
    for module, body in probe_sources().items():
        (src / module).mkdir()
        (src / module / "stub.mgn").write_text("namespace Mgnc\\" + module + ";\n" + body)
    cases = list(examples())
    assert len(cases) == 543 * 4
    subprocess.run([args.seed.resolve(), "build", "mognitio.toml", "-o", "probe"], cwd=out, check=True)
    subprocess.run([out / "probe", *cases], cwd=out, check=True)
    print(f"Verified {len(cases)} rooted graphs and 11 rejected plans.")


if __name__ == "__main__":
    main()
