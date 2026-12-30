#!/usr/bin/env python3
"""Build the production manifest reader and exercise its private quoted strings."""
import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "compiler/mgnc/src"


# Add a test-only entry to the copy, keeping the production schema unchanged.
PROBE = r'''
public let readForTest:Function(String,String):Result<String,Diagnostic>=function(mode:String,text:String):Result<String,Diagnostic>{
 let chars:Source=source(text);
 branch when{mode=="key"=>{
  let key:KeyRead=try keyPath(chars,0);
  branch when{key->parts->length()!=1||key->next!=chars->chars->count=>{
   return Result<String,Diagnostic>::Err(bad(chars,0));
  },else=>unit};
  return Result<String,Diagnostic>::Ok(at(key->parts,0));
 },else=>unit};
 let value:TextRead=try quoted(chars,0,false);
 branch when{value->next!=chars->chars->count=>Result<String,Diagnostic>::Err(bad(chars,value->next)),
  else=>Result<String,Diagnostic>::Ok(value->value)}
};
'''

DRIVER = r'''namespace Mgnc;
use Mgnc\Data\{Diagnostic,number};
use Mgnc\Manifest\{readForTest};
use Mgnc\TextUtil\{at};
use Std\Io\{writeStdout};
let main:Function(List<String>):Int=function(args:List<String>):Int{
 branch on readForTest(at(args,0),at(args,1)){
  Result<String,Diagnostic>::Ok(text:String)=>{discard writeStdout(text);0},
  Result<String,Diagnostic>::Err(error:Diagnostic)=>{
   discard writeStdout(error->phase+"@"+number(error->span->start));1
  }
 }
};
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    out = args.output.resolve()
    src = out / "src"
    out.mkdir(parents=True, exist_ok=False)
    subprocess.run([sys.executable, ROOT / "tests/mgnc/generate-unicode.py", "--check",
                    SRC / "WholeUnicode/unicode.mgn"], check=True)
    for name in ("Data", "Width", "TextUtil", "Manifest", "WholeUnicode", "IntMap", "Tables"):
        shutil.copytree(SRC / name, src / name)
    with (src / "Manifest/manifest.mgn").open("a", encoding="utf-8") as module:
        module.write(PROBE)
    (src / "probe.mgn").write_text(DRIVER)
    (out / "mognitio.toml").write_text('[project]\nname="probe"\nroot_namespace="Mgnc"\n')
    subprocess.run([args.seed.resolve(), "build", "mognitio.toml", "-o", "probe"], cwd=out, check=True)

    count = 0

    def check(mode, text, expected, status=0):
        nonlocal count
        response = subprocess.run([out / "probe", mode, text], capture_output=True, timeout=10)
        assert (response.returncode, response.stdout, response.stderr) == (status, expected.encode(), b""), response
        count += 1

    # Exercise both ends of every page, including the shortened D000 page.
    scalars = sorted({i + offset for i in range(0, 0x110000, 4096) for offset in (0, 4095)
                      if not 0xD800 <= i + offset <= 0xDFFF} | {0x7F, 0x80, 0xD7FF, 0x1F34E})
    samples = ['"' + "".join(f"\\U{i:08X}" for i in scalars) + '"',
               '"' + "".join(f"\\u{i:04x}" for i in scalars if i <= 0xFFFF) + '"',
               '"Core/é.🍎.mgn"', r'"Core/\u00e9.\U0001F34E.mgn"', r'"Core/e\u0301.mgn"',
               r'"a\u002eb#c\".mgn"', r"'\uD800\U00110000'", r'"\u005Cu0041"']
    for text in samples:
        expected = tomllib.loads("x = " + text)["x"]
        check("value", text, expected)
        check("key", text, expected)
    for escape in (r"\uD800", r"\udfff", r"\U0000DFFF", r"\U00110000",
                   r"\UFFFFFFFF", r"\u000", r"\U0000000", r"\u12G4", r"\U0000000Z"):
        for mode in ("key", "value"):
            check(mode, '"é' + escape + '"', "manifest@3", 1)
    multiline = '"""\n\\u00E9\\\n  \\U0001F34E"""'
    check("value", multiline, tomllib.loads("x = " + multiline)["x"])
    check("key", multiline, "manifest@0", 1)
    print(f"Verified {count} TOML key/value cases across {len(scalars)} scalars.")


if __name__ == "__main__":
    main()
