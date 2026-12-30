#!/usr/bin/env python3
"""Compile the production manifest reader and verify schema, histories and spans."""
import argparse
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[2]
DRIVER = r'''namespace Mgnc;
use Mgnc\Manifest\{Manifest,Dependency,FilePin,parse};
use Mgnc\Data\{Diagnostic,Related,number};
use Mgnc\TextUtil\{at};
use Std\Io\{writeStdout,readStdin,IoError};
let main:Function(List<String>):Int=function(args:List<String>):Int{
 let input:String=branch on readStdin(){Result<String,IoError>::Ok(text:String)=>text,Result<String,IoError>::Err(error:IoError)=>{return 2;}};
 branch on parse(input){
  Result<Manifest,Diagnostic>::Ok(manifest:Manifest)=>{
   discard writeStdout(manifest->name+"|"+manifest->root+"|"+number(manifest->dependenciesSpan->start)+":"+number(manifest->dependenciesSpan->end)+"\n");
   loop over(manifest->dependencies as dep:Dependency){discard writeStdout(dep->id+"|"+dep->version+"|"+dep->root+"|"+number(dep->filesSpan->start)+":"+number(dep->filesSpan->end)+"\n");
    loop over(dep->files as pin:FilePin){discard writeStdout(pin->path+"|"+number(pin->keySpan->start)+":"+number(pin->keySpan->end)+"|"+number(pin->valueSpan->start)+":"+number(pin->valueSpan->end)+"\n");};
   };0
  },Result<Manifest,Diagnostic>::Err(error:Diagnostic)=>{
   discard writeStdout(error->phase+"|"+number(error->span->start)+":"+number(error->span->end)+"|"+number(error->span->line)+":"+number(error->span->column)+"|"+error->message+"\n");
   loop over(error->related as previous:Related){discard writeStdout(number(previous->span->start)+":"+number(previous->span->end)+"\n");};1
  }
 }
};'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seed', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    for name in ('Data', 'Width', 'TextUtil', 'Manifest', 'WholeUnicode', 'IntMap', 'Tables'):
        shutil.copytree(ROOT / 'compiler/mgnc/src' / name, out / 'src' / name)
    (out / 'src/probe.mgn').write_text(DRIVER)
    (out / 'mognitio.toml').write_text('[project]\nname="probe"\nroot_namespace="Mgnc"\n')
    subprocess.run([args.seed.resolve(), 'build', 'mognitio.toml', '-o', 'probe'], cwd=out, check=True)
    count = 0

    def check(text, valid=True, primary=None, related=None):
        nonlocal count
        result = subprocess.run([out / 'probe'], input=text.encode(), capture_output=True, timeout=20)
        assert result.returncode == (0 if valid else 1), (text, result)
        assert not result.stderr, result
        lines = result.stdout.decode().splitlines()
        if primary is not None:
            start = text.encode().index(primary.encode())
            assert lines[0].split('|')[1] == f'{start}:{start + len(primary.encode())}', (text, lines)
        if related is not None:
            start = text.encode().index(related.encode())
            assert lines[1] == f'{start}:{start + len(related.encode())}', (text, lines)
        count += 1
        return lines

    project = '[project]\nname="docs"\nroot_namespace="Docs"\n'
    digest = 'a' * 64
    dep = '[dependencies.levi]\nversion="0.0.2"\nroot_namespace="Levi"\n'
    files = '[dependencies.levi.files]\n"Core/あ.mgn"="' + digest + '"\n'
    check(project)
    for quote in ('"', "'"):
        for ending in ('\n', '\r\n', '\r'):
            prefix = '[project]\nname=' + quote + 'あbc'
            text = prefix + ending + 'root_namespace="Docs"\n'
            first = len(prefix.encode())
            assert check(text, False)[0].split('|')[1:3] == [f'{first}:{first + 1}', '2:10']
    for bad in ('\x01', '\x7f', '\\q'):
        check(project.replace('docs', 'do' + bad + 'cs'), False, bad[-1])
    check('project={name="docs",root_namespace="Docs"}\n')
    check('project.name="docs"\nproject.root_namespace="Docs"\n')
    check('"project".name="docs"\nproject.root_namespace="Docs"\n')
    check("'project'.name='docs'\n'project'.root_namespace='Docs'\n")
    check(project + dep.replace('dependencies.', "'dependencies'.") +
          files.replace('dependencies.levi.files', '"dependencies"."levi".files'))
    check(project + dep + files.replace('Core/あ.mgn', '.hidden.mgn'))
    check('"project"..name="docs"\nproject.root_namespace="Docs"\n', False)
    check(project + dep + files)
    check(project + 'dependencies={}', False)
    check(project + '[dependencies]\n', False, '[dependencies]')
    for version in ('0.0.0', '12.123456789012345678901234567890.7'):
        check(project + dep.replace('0.0.2', version) + files)
    for version in ('00.0.2', '1.02.3', '1.2', '1.2.3.4', 'v1.2.3', '1.2.3-a', '１.2.3'):
        check(project + dep.replace('0.0.2', version) + files, False, '"' + version + '"')
    for identifier in ('let', 'public', '_a', 'A', 'a-b'):
        check(project + dep.replace('levi', identifier) + files.replace('levi', identifier), False)
    for path in ('.mgn', 'あ.mgn', 'Core/a.b.mgn', 'Core/か\u3099.mgn'):
        check(project + dep + files.replace('Core/あ.mgn', path))
    for path in ('/a.mgn', '../a.mgn', 'Core//a.mgn', 'Core/../a.mgn', 'Core/a.MGN', 'Core/a.mgn.txt', 'Core/let/a.mgn'):
        check(project + dep + files.replace('Core/あ.mgn', path), False)
    for value in ('a' * 63, 'A' * 64, 'g' * 64):
        check(project + dep + files.replace(digest, value), False, '"' + value + '"')
    # Headers may define implicit parents, but cannot redefine dotted parents.
    check(project + files + dep)
    dotted = dep + 'files."a.mgn"="' + digest + '"\nfiles."b.mgn"="' + digest + '"\n'
    check(project + dotted)
    check(project + dotted + '[dependencies.levi.files]\n', False, '[dependencies.levi.files]')
    explicit = project + files + dep + 'files."b.mgn"="' + digest + '"\n'
    # The rejected intermediate key is the second files occurrence.
    result = check(explicit, False)
    assert result[0].split('|')[1] == f'{explicit.encode().rindex(b"files.")}:{explicit.encode().rindex(b"files.") + 5}', result
    assert result[1] == f'{explicit.index("[dependencies.levi.files]")}:{explicit.index("[dependencies.levi.files]") + 25}', result
    inline = 'project={name="docs",root_namespace="Docs"}\ndependencies={levi={version="0.0.2",root_namespace="Levi",files={"a.mgn"="' + digest + '"}}}\n'
    check(inline)
    check(inline + '[dependencies.other]\n', False)
    check(inline.replace('}}}', ',}}}'), False)
    check(project + dep + files + '"Core/\\u3042.mgn"="' + digest + '"\n', False)
    check(project + dep + files + 'unknown="x"\n', False)
    check(project + dep.replace('version="0.0.2"\n', '') + files, False, '[dependencies.levi]')
    for root in ('Docs', 'Docs\\\\Core', 'Std', 'Std\\\\Core'):
        check(project + dep.replace('"Levi"', '"' + root + '"') + files, False)
    check(project + dep.replace('"Levi"', '"DocsTools"') + files)
    # Quoted key spans include literal UTF-8; CRLF retains byte and scalar positions.
    text = '# 😀\r\n' + (project + dep + files).replace('\n', '\r\n')
    lines = check(text)
    key = '"Core/あ.mgn"'
    start = text.encode().index(key.encode())
    assert lines[2].split('|')[1] == f'{start}:{start + len(key.encode())}', lines
    # Large file tables exercise indexed child lookup and cached positions.
    large = project + dep + '[dependencies.levi.files]\n' + ''.join(f'"Core/f{i}.mgn"="{digest}"\n' for i in range(2000))
    check(large)
    print(f'Verified {count} manifest schema/history/span cases including 2000 file pins.')


if __name__ == '__main__':
    main()
