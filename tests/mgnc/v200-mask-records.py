#!/usr/bin/env python3
"""Check full root mask records, split representations and diagnostic priority."""
from pathlib import Path
import argparse
import importlib.util
import subprocess

spec = importlib.util.spec_from_file_location('pruning', Path(__file__).with_name('v180-prune-storage.py'))
pruning = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pruning)

ENTRY = r'''namespace Mgnc;
use Mgnc\Data\{Diagnostic,Span,empty};
use Mgnc\IntMap\{Map,create,put};
use Mgnc\Machine\{Code,Record,label,field,reference,raw,flush};
use Mgnc\WholeContractMachine\{bitmapData,exactBitmap};
use Std\Numeric\{Bits};
let live:List<Bits<64>>=List<Bits<64>>[Bits<64>{18446744073709551615},Bits<64>{1}];
let tags:List<Bits<64>>=List<Bits<64>>[Bits<64>{9223372036854775808},Bits<64>{0}];
let test:Function(Code,Bool,String):Unit=function(code:Code,aligned:Bool,message:String):Unit{
 let span:Span=Span{start:0,end:0,line:1,column:1};
 let labels:Map=branch on put(create(),42,0){Result<Map,Diagnostic>::Ok(m:Map)=>m,Result<Map,Diagnostic>::Err(e:Diagnostic)=>panic{"labels"}};
 let direct:Bool=branch on exactBitmap(code,1,65,live,tags){Result<Bool,Diagnostic>::Ok(v:Bool)=>v,Result<Bool,Diagnostic>::Err(e:Diagnostic)=>panic{"alignment"}};
 assert direct==aligned;
 branch on bitmapData(code,labels,42,65,live,tags,span){
  Result<Unit,Diagnostic>::Ok(u:Unit)=>{assert message=="";},
  Result<Unit,Diagnostic>::Err(e:Diagnostic)=>{assert message!="";assert e->message=="whole IR: "+message;}
 };
};
let main:Function(List<String>):Int=function(args:List<String>):Int{
 let start:Code=label(Code{records:empty<Record>(),nextLabel:51,pending:List<Int>[]},42);
 let header:Code=field(start,4,4294967361);
 let first:Code=field(field(header,4,-1),4,1);
 let prefix:Code=field(first,4,-9223372036854775808);
 let full:Code=field(prefix,4,0);
 test(full,true,"");test(label(full,43),true,"");
 test(field(field(prefix,3,0),3,0),false,"");
 test(flush(raw(prefix,List<Int>[0,0,0,0,0,0,0,0])),false,"");
 let mismatch:String="contract emitted root bitmap data";
 test(prefix,false,mismatch);test(field(prefix,4,1),false,mismatch);
 test(field(full,4,0),false,mismatch);
 test(field(field(first,4,0),4,0),false,mismatch);
 test(field(field(field(field(header,4,0),4,1),4,-9223372036854775808),4,0),false,mismatch);
 test(field(field(field(field(field(start,4,65),4,-1),4,1),4,-9223372036854775808),4,0),false,mismatch);
 test(field(raw(prefix,List<Int>[0]),4,0),false,mismatch);
 test(reference(field(header,4,1),5,42),false,"contract bitmap scalar data only");
 0
};
'''


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--compiler', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    source = Path(__file__).resolve().parents[2] / 'compiler/mgnc'
    pruning.project(source, out / 'source', ENTRY)
    verifier = out / 'source/src/WholeContractMachine/verify.mgn'
    content = verifier.read_text()
    for name in ('bitmapData', 'exactBitmap'):
        signature = f'\nlet {name}:'
        assert content.count(signature) == 1
        content = content.replace(signature, f'\npublic let {name}:')
    verifier.write_text(content)
    binary = out / 'test'
    subprocess.run([args.compiler.resolve(), 'build', out / 'source/mognitio.toml', '-o', binary],
                   check=True, timeout=1200)
    subprocess.run([binary], check=True, timeout=60)
    print('MASK_RECORDS_OK aligned=2 split=2 rejected=8')


if __name__ == '__main__':
    main()
