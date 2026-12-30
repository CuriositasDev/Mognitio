#!/usr/bin/env python3
"""Check the native scalar loop and its guarded fallback using the compiler's source."""
import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import tempfile

SOURCE = Path(__file__).resolve().parents[2] / "compiler/mgnc/src"
VERIFY = r'''
public let checkOrdinals:Function():Bool=function():Bool{
 var value:Int=0;
 loop over(pages as page:String){
  loop over(page->scalars() as s:String){
   branch when{number(s)!=value=>{return false;},else=>unit};
   value=value+1;branch when{value==55296=>{value=57344;},else=>unit};
  };
 };
 value==1114112&&number("")== -1&&number("ab")== -1
};
'''
PROBE = r'''namespace Mgnc;
use Std\Io\{writeStdout,readStdin,IoError};
use Mgnc\WholeUnicode\{checkOrdinals};
use Mgnc\SourceDigest\{digest};
let main:Function(List<String>):Int=function(args:List<String>):Int{
 branch when{args->length()==0=>{branch when{checkOrdinals()=>{return 0;},else=>{return 1;}};},else=>unit};
 let text:String=branch on readStdin(){
  Result<String,IoError>::Ok(value:String)=>value,Result<String,IoError>::Err(error:IoError)=>{return 2;}};
 discard writeStdout(digest(text));0
};
'''
FALLBACK = r'''namespace Mgnc;
use Mgnc\WholeUnicode\{number};
let main:Function(List<String>):Int=function(args:List<String>):Int{
 branch when{number("\u{1010}")==EXPECTED=>0,else=>1}
};
'''


def variants(text):
    yield "increment", text.replace("value=value+1;branch when{value==55296",
                                    "value=value+2;branch when{value==55296"), 0x2020
    yield "gap", text.replace(r"\u{100f}\u{1010}", r"\u{1010}\u{1010}"), 0x100f
    rows = text.splitlines(keepends=True)
    pages = [i for i, line in enumerate(rows) if line.startswith('"\\u{')]
    assert len(pages) == 272
    a, b = pages[1:3]
    rows[a], rows[b] = rows[b], rows[a]
    yield "order", "".join(rows), 0x2010


def exercise(cli, root, mutations):
    src = root / "src"
    for module in ("Data", "Width", "TextUtil", "WholeUnicode", "SourceDigest", "Utf8"):
        shutil.copytree(SOURCE / module, src / module)
    (root / "mognitio.toml").write_text('[project]\nname="probe"\nroot_namespace="Mgnc"\n')
    table = src / "WholeUnicode/unicode.mgn"
    original = table.read_text()

    def build(name, contents, main):
        table.write_text(contents)
        (src / "probe.mgn").write_text(main)
        image = root / name
        subprocess.run([cli, "build", "mognitio.toml", "-o", name], cwd=root, check=True, timeout=360)
        subprocess.run([image], cwd=root, check=True, timeout=60)
        return image

    image = build("ordinals", original + VERIFY, PROBE)
    for text in ("x" * 4096, "😀" * 1024, "".join(map(chr, range(0x10fc00, 0x110000)))):
        data = text.encode()
        assert len(data) == 4096
        result = subprocess.run([image, "hash"], cwd=root, input=data, capture_output=True, check=True, timeout=10)
        assert result.stdout == hashlib.sha256(data).hexdigest().encode() and not result.stderr
    print("PASS 1112064 scalar values, empty and multi-scalar strings, three UTF-8 digests", flush=True)
    if mutations:
        for name, changed, expected in variants(original):
            assert changed != original
            build(name, changed, FALLBACK.replace("EXPECTED", str(expected)))
            print("PASS fallback", name, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, required=True)
    parser.add_argument("--mutations", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temporary:
        exercise(args.cli.resolve(), Path(temporary), args.mutations)
