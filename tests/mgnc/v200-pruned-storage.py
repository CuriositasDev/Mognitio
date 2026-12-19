#!/usr/bin/env python3
"""Round trip pruned storage at every field bound and verify persistent edits."""
import argparse
import importlib.util
from pathlib import Path
import subprocess

spec = importlib.util.spec_from_file_location('pruning', Path(__file__).with_name('v180-prune-storage.py'))
pruning = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pruning)

FIELDS = {
    'symbol': (-2048, 2047), 'slot': (-1, 4094), 'rule': (-1, 4094),
    'alternatives': (-1, 16777214), 'start': (0, 1048575),
    'end': (0, 1048575), 'split': (-1, 1048574),
    'left': (-1, 1073741822), 'right': (-1, 1073741822),
}

HEADER = r'''namespace Mgnc;
use Mgnc\Data\{Diagnostic,lookup};
use Mgnc\ForestData\{ForestNode};
use Mgnc\NodeStorage\{NodeStore,StoredPage,NodePage,CompactPage,emptyNodes,addPruned,getNode,setNode};
let same:Function(ForestNode,ForestNode):Bool=function(a:ForestNode,b:ForestNode):Bool{
 __SAME__
};
let read:Function(NodeStore,Int):ForestNode=function(nodes:NodeStore,index:Int):ForestNode{
 branch on getNode(nodes,index){Result<ForestNode,Diagnostic>::Ok(n:ForestNode)=>n,Result<ForestNode,Diagnostic>::Err(e:Diagnostic)=>panic{"node read"}}
};
let compact:Function(NodeStore):Bool=function(nodes:NodeStore):Bool{
 let page:StoredPage=branch on lookup<StoredPage>(nodes->pages,0){Result<StoredPage,Diagnostic>::Ok(p:StoredPage)=>p,Result<StoredPage,Diagnostic>::Err(e:Diagnostic)=>panic{"page read"}};
 branch on page{StoredPage::Plain(raw:NodePage)=>false,StoredPage::Compact(packed:CompactPage)=>true}
};
let main:Function(List<String>):Int=function(args:List<String>):Int{
 let low:ForestNode=__LOW__;let high:ForestNode=__HIGH__;
 let exceptions:List<ForestNode>=__EXCEPTIONS__;
 var nodes:NodeStore=emptyNodes();var index:Int=0;
 loop while(index<33){
  nodes=addPruned(nodes,branch when{index%2==0=>low,else=>high});index=index+1;
 };
 assert compact(nodes);index=0;
 loop while(index<33){
  assert same(read(nodes,index),branch when{index%2==0=>low,else=>high});index=index+1;
 };
 loop over(exceptions as unusual:ForestNode){
  var mixed:NodeStore=emptyNodes();index=0;
  loop while(index<17){mixed=addPruned(mixed,branch when{index==7=>unusual,else=>low});index=index+1;};
  assert !compact(mixed);assert same(read(mixed,7),unusual);assert same(read(mixed,8),low);
  let updated:NodeStore=branch on setNode(nodes,7,unusual){Result<NodeStore,Diagnostic>::Ok(table:NodeStore)=>table,Result<NodeStore,Diagnostic>::Err(e:Diagnostic)=>panic{"node edit"}};
  assert same(read(updated,7),unusual);assert same(read(nodes,7),high);assert same(read(updated,9),high);
  assert same(read(updated,18),low);assert same(read(updated,32),low);
 };0
};
'''


def literal(values):
    return 'ForestNode{' + ','.join(f'{k}:{v}' for k, v in values.items()) + '}'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--compiler', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    low, high = [{k: bounds[i] for k, bounds in FIELDS.items()} for i in range(2)]
    exceptions = [literal({**low, k: x}) for k, (l, h) in FIELDS.items() for x in (l - 1, h + 1)]
    exceptions.append(literal(dict(low, left=2**128)))
    code = HEADER.replace('__SAME__', '&&'.join(f'a->{k}==b->{k}' for k in FIELDS))
    code = code.replace('__LOW__', literal(low)).replace('__HIGH__', literal(high))
    code = code.replace('__EXCEPTIONS__', 'List<ForestNode>[' + ','.join(exceptions) + ']')
    source = Path(__file__).resolve().parents[2] / 'compiler/mgnc'
    pruning.project(source, output / 'source', code)
    binary = output / 'roundtrip'
    subprocess.run([args.compiler.resolve(), 'build', output / 'source/mognitio.toml', '-o', binary],
                   check=True, timeout=600)
    subprocess.run([binary], check=True, timeout=60)
    print('PRUNED_STORAGE_OK nodes=33 exceptional_pages=' + str(len(exceptions)))


if __name__ == '__main__':
    main()
