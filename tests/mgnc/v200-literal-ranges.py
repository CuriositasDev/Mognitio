#!/usr/bin/env python3
"""Check decoded ranges against independent UTF-8 bytes and malformed parts."""
import argparse
import importlib.util
import json
from pathlib import Path
import subprocess

spec = importlib.util.spec_from_file_location('pruning', Path(__file__).with_name('v180-prune-storage.py'))
pruning = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pruning)

ENTRY = r'''namespace Mgnc;
use Mgnc\Data\{Span,Diagnostic};
use Mgnc\WholeIR\{TextPart,ScalarRange};
use Mgnc\LiteralText\{decode};
use Mgnc\WholeLiteral\{Encoded,encode};
use Mgnc\WholeLiteralCheck\{verify};
use Mgnc\WholeShape\{textEqual};
let span:Span=Span{start:0,end:0,line:1,column:1};
let equal:Function(List<TextPart>,List<TextPart>):Bool=function(a:List<TextPart>,b:List<TextPart>):Bool{
 branch on textEqual(a,b){Result<Bool,Diagnostic>::Ok(value:Bool)=>value,Result<Bool,Diagnostic>::Err(e:Diagnostic)=>panic{"comparison"}}
};
let test:Function(String,List<Int>,Int,Int):Unit=function(source:String,expected:List<Int>,count:Int,size:Int):Unit{
 let parts:List<TextPart>=branch on decode(source,span){Result<List<TextPart>,Diagnostic>::Ok(p:List<TextPart>)=>p,Result<List<TextPart>,Diagnostic>::Err(e:Diagnostic)=>panic{"decode"}};
 assert parts->length()==size;assert equal(parts,parts);
 let encoded:Encoded=branch on encode(parts,span){Result<Encoded,Diagnostic>::Ok(output:Encoded)=>output,Result<Encoded,Diagnostic>::Err(e:Diagnostic)=>panic{"encode"}};
 assert encoded->scalars==count;
 assert encoded->bytes->length()==expected->length();
 var i:Int=0;loop over(expected as byte:Int){
  let actual:Int=branch on encoded->bytes->at(i){Result<Int,IndexError>::Ok(n:Int)=>n,Result<Int,IndexError>::Err(e:IndexError)=>panic{"byte"}};
  assert actual==byte;i=i+1;
 };
 branch on verify(parts,expected,count,span){Result<Unit,Diagnostic>::Ok(u:Unit)=>unit,Result<Unit,Diagnostic>::Err(e:Diagnostic)=>panic{"verify"}};
};
let main:Function(List<String>):Int=function(args:List<String>):Int{
 __TESTS__
 let valid:List<TextPart>=List<TextPart>[TextPart::Range(ScalarRange{first:65,last:66})];
 assert !equal(valid,List<TextPart>[TextPart::Range(ScalarRange{first:65,last:67})]);
 assert !equal(valid,List<TextPart>[TextPart::Range(ScalarRange{first:64,last:66})]);
 assert !equal(valid,List<TextPart>[TextPart::Scalar(65)]);
 assert !equal(List<TextPart>[TextPart::Text("AB")],valid);
 branch on verify(valid,List<Int>[65,67],2,span){Result<Unit,Diagnostic>::Ok(u:Unit)=>panic{"wrong scalar"},Result<Unit,Diagnostic>::Err(e:Diagnostic)=>unit};
 loop over(List<TextPart>[TextPart::Range(ScalarRange{first:0,last:0}),TextPart::Range(ScalarRange{first:1,last:0}),TextPart::Range(ScalarRange{first:-1,last:0}),TextPart::Range(ScalarRange{first:55295,last:57344}),TextPart::Range(ScalarRange{first:1114111,last:1114112})] as part:TextPart){
  let malformed:List<TextPart>=List<TextPart>[part];
  branch on encode(malformed,span){Result<Encoded,Diagnostic>::Ok(output:Encoded)=>panic{"invalid range"},Result<Encoded,Diagnostic>::Err(e:Diagnostic)=>unit};
  branch on verify(malformed,List<Int>[],0,span){Result<Unit,Diagnostic>::Ok(u:Unit)=>panic{"invalid range"},Result<Unit,Diagnostic>::Err(e:Diagnostic)=>unit};
 };
 loop over(List<String>["\"\\u{d800}\"","\"\\u{41}\\u{110000}\"","\"\\u{41}\\u{}\""] as bad:String){
  branch on decode(bad,span){Result<List<TextPart>,Diagnostic>::Ok(p:List<TextPart>)=>panic{"bad escape"},Result<List<TextPart>,Diagnostic>::Err(e:Diagnostic)=>unit};
 };0
};
'''


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--compiler', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    cases = [
        ('', '', 0), ('raw', 'raw', 1), (r'\u{0}', '\0', 1),
        (r'a\u{41}\u{42}x\u{43}\u{44}b', 'aABxCDb', 5),
        (r'\u{41}\n\u{42}\u{43}\t', 'A\nBC\t', 4),
        (r'\u{41}\u{42}\u{42}\u{41}', 'ABBA', 3),
        (r'\u{d7ff}\u{e000}', '\ud7ff\ue000', 2),
    ]
    for upper in [1, 128, 2048, 65536, 1114111]:
        chars = [upper - 1, upper]
        cases.append((''.join(r'\u{%x}' % x for x in chars), ''.join(map(chr, chars)), 1))
    tests = []
    for source, text, parts in cases:
        quoted = json.dumps('"' + source + '"')
        expected = list(text.encode('utf-8'))
        tests.append(f'test({quoted},List<Int>{expected},{len(text)},{parts});')
    code = ENTRY.replace('__TESTS__', '\n '.join(tests))
    pruning.project(Path(__file__).resolve().parents[2] / 'compiler/mgnc', out / 'source', code)
    binary = out / 'ranges'
    subprocess.run([args.compiler.resolve(), 'build', out / 'source/mognitio.toml', '-o', binary],
                   check=True, timeout=1200)
    subprocess.run([binary], check=True, timeout=60)
    print(f'LITERAL_RANGES_OK valid={len(cases)} malformed_ranges=5 malformed_escapes=3')


if __name__ == '__main__':
    main()
