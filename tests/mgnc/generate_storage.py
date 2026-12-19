#!/usr/bin/env python3
import argparse
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
def pruned_pages(lanes):
 # The parser can update chart pages frequently. Only pages copied into the
 # pruned forest are candidates for compact storage. Any outlier keeps the
 # entire page in the original representation, with no new input limit.
 columns=('grammar','positions','edges')
 fields=''.join(f'{field}{i}:Int;' for i in range(lanes) for field in columns)
 values=','.join(f'{field}{i}:{field}(v{i})' for i in range(lanes) for field in columns)
 eligible='&&'.join(f'fits(v{i})' for i in range(lanes))
 select='\n'.join(('else' if i==lanes-1 else f'lane=={i}')+
                  f'=>unpack(page->grammar{i},page->positions{i},page->edges{i}),' for i in range(lanes))
 return [
  'public type CompactPage=product{'+fields+'};',
  'public type StoredPage=sum{Plain(NodePage);Compact(CompactPage);};',
  '''// All packed operands are nonnegative and fit in 60 payload bits.
// Grammar uses 12, 12, 12 and 24 bits. Bias sentinel-bearing fields
// before division so quotient and remainder always round consistently.
let fits:Function(ForestNode):Bool=function(n:ForestNode):Bool{
 n->symbol>=-2048&&n->symbol<2048&&n->slot>=-1&&n->slot<4095&&n->rule>=-1&&n->rule<4095&&n->alternatives>=-1&&n->alternatives<16777215
 &&n->start>=0&&n->start<1048576&&n->end>=0&&n->end<1048576&&n->split>=-1&&n->split<1048575
 &&n->left>=-1&&n->left<1073741823&&n->right>=-1&&n->right<1073741823
};
let grammar:Function(ForestNode):Int=function(n:ForestNode):Int{
 ((n->symbol+2048)*4096+n->slot+1)*68719476736+(n->rule+1)*16777216+n->alternatives+1
};
let positions:Function(ForestNode):Int=function(n:ForestNode):Int{
 (n->start*1048576+n->end)*1048576+n->split+1
};
let edges:Function(ForestNode):Int=function(n:ForestNode):Int{(n->left+1)*1073741824+n->right+1};
let unpack:Function(Int,Int,Int):ForestNode=function(g:Int,p:Int,e:Int):ForestNode{
 ForestNode{symbol:g/281474976710656-2048,slot:g/68719476736%4096-1,rule:g/16777216%4096-1,alternatives:g%16777216-1,
  start:p/1099511627776,end:p/1048576%1048576,split:p%1048576-1,left:e/1073741824-1,right:e%1073741824-1}
};''',
  'let readCompact:Function(CompactPage,Int):ForestNode=function(page:CompactPage,lane:Int):ForestNode{branch when{',
  select,'}};',
 ],f' branch when{{compact&&{eligible}=>{{return StoredPage::Compact(CompactPage{{{values}}});}},else=>unit}};'

def materialize(lanes):
 return [
  'let expand:Function(StoredPage):NodePage=function(stored:StoredPage):NodePage{branch on stored{',
  ' StoredPage::Plain(page:NodePage)=>page,StoredPage::Compact(dense:CompactPage)=>{',
  '  var values:List<ForestNode>=List<ForestNode>[];var lane:Int=0;',
  f'  loop while(lane<{lanes}){{values=values->append(readCompact(dense,lane));lane=lane+1;}};',
  '  branch on packPage(values,false){StoredPage::Plain(plain:NodePage)=>plain,StoredPage::Compact(other:CompactPage)=>panic{"expected expanded page"}}',
  ' }}};',
  'public let addNode:Function(NodeStore,ForestNode):NodeStore=function(table:NodeStore,value:ForestNode):NodeStore{appendNode(table,value,false)};',
  'public let addPruned:Function(NodeStore,ForestNode):NodeStore=function(table:NodeStore,value:ForestNode):NodeStore{appendNode(table,value,true)};']


def generate(prefix,record,fields,lanes):
 page=prefix+'Page';store=prefix+'Store';lines=['namespace Mgnc\\'+prefix+'Storage;',r'use Mgnc\Data\{Paged,empty,push,lookup,Diagnostic,problem,Span};',r'use Mgnc\Tables\{replaceItem,replaceList,atList};','use Mgnc\\'+('SourceData' if prefix=='Token' else 'ForestData')+'\\{'+record+'};','// Generated scalar pages: no mutable collection, raw pointer, or seed/runtime extension.']
 stored='StoredPage' if prefix=='Node' else page
 lines+=['public type '+page+'=product{'+''.join(f'{f}{i}:'+('String' if f=='text' else 'Int')+';' for i in range(lanes) for f in fields)+'};']
 if prefix=='Node':
  compact,attempt=pruned_pages(lanes)
  lines+=compact
 lines+=['public type '+store+'=product{pages:Paged<'+stored+'>;tail:List<'+record+'>;count:Int;};','let zero:'+page+'='+page+'{'+','.join(f'{f}{i}:'+('""' if f=='text' else '0') for i in range(lanes) for f in fields)+'};',f'public let empty{prefix}s:Function():{store}=function():{store}{{{store}{{pages:empty<{stored}>(),tail:List<{record}>[],count:0}}}};']
 lines+=[f'let writePage:Function({page},Int,{record}):{page}=function(page:{page},lane:Int,value:{record}):{page}{{',page+'{'+','.join(f'{f}{i}:branch when{{lane=={i}=>value->{f},else=>page->{f}{i}}}' for i in range(lanes) for f in fields)+'}','};']
 lines+=[f'let readPage:Function({page},Int):{record}=function(page:{page},lane:Int):{record}{{branch when{{']
 for i in range(lanes):lines.append(('else' if i==lanes-1 else 'lane=='+str(i))+'=>'+record+'{'+','.join(f'{f}:page->{f}{i}' for f in fields)+'},')
 lines+=['}};']
 arg=',Bool' if prefix=='Node' else ''
 option=',compact:Bool' if prefix=='Node' else ''
 lines += [f'let packPage:Function(List<{record}>{arg}):{stored}=function(values:List<{record}>{option}):{stored}{{']
 for i in range(lanes):lines.append(f' let v{i}:{record}=branch on values->at({i}){{Result<{record},IndexError>::Ok(value:{record})=>value,Result<{record},IndexError>::Err(error:IndexError)=>panic {{"incomplete scalar page"}}}};')
 plain=page+'{'+','.join(f'{f}{i}:v{i}->{f}' for i in range(lanes) for f in fields)+'}'
 if prefix=='Node':lines += [attempt,' StoredPage::Plain('+plain+')','};']
 else:lines += [plain,'};']
 add='let appendNode' if prefix=='Node' else f'public let add{prefix}'
 flag=',compact' if prefix=='Node' else ''
 lines += [f'{add}:Function({store},{record}{arg}):{store}=function(table:{store},value:{record}{option}):{store}{{',
  f' var pages:Paged<{stored}>=table->pages;var tail:List<{record}>=table->tail;',
  f' branch when{{tail->length()=={lanes}=>{{pages=push<{stored}>(pages,packPage(tail{flag}));tail=List<{record}>[];}},else=>unit}};',
  f' {store}{{pages:pages,tail:tail->append(value),count:table->count+1}}','};']
 if prefix=='Node':lines+=materialize(lanes)
 lines+=[f'public let get{prefix}:Function({store},Int):Result<{record},Diagnostic>=function(table:{store},index:Int):Result<{record},Diagnostic>{{',f' branch when{{index<0||index>=table->count=>{{return Result<{record},Diagnostic>::Err(problem("internal",Span{{start:0,end:0,line:1,column:1}},"invalid {prefix.lower()} arena index"));}},else=>unit}};']
 if prefix in ('Node','Item'):
  lines += [f' let pageIndex:Int=index/{lanes};let lane:Int=index%{lanes};',f' branch when{{pageIndex==table->pages->count=>{{return atList<{record}>(table->tail,lane);}},else=>unit}};']
  if prefix=='Node':
   lines += [' branch on try lookup<StoredPage>(table->pages,pageIndex){',
             ' StoredPage::Compact(dense:CompactPage)=>Result<ForestNode,Diagnostic>::Ok(readCompact(dense,lane)),',
             ' StoredPage::Plain(page:NodePage)=>Result<ForestNode,Diagnostic>::Ok(branch when{']
  else:lines += [f' let page:{page}=try lookup<{page}>(table->pages,pageIndex);',f' Result<{record},Diagnostic>::Ok(branch when{{']
  for i in range(lanes):lines.append(('else' if i==lanes-1 else 'lane=='+str(i))+'=>'+record+'{'+','.join(f'{f}:page->{f}{i}' for f in fields)+'},')
  lines += ['})']
  if prefix=='Node':lines+=[' }']
  lines+=['};']
 else:
  lines += [f' branch when{{index/{lanes}==table->pages->count=>{{return atList<{record}>(table->tail,index%{lanes});}},else=>unit}};',f' let page:{page}=try lookup<{page}>(table->pages,index/{lanes});',f' Result<{record},Diagnostic>::Ok(readPage(page,index%{lanes}))','};']
 prior=f'try lookup<{stored}>(table->pages,index/{lanes})'
 update=f'writePage(previous,index%{lanes},value)'
 if prefix=='Node':
  prior='expand('+prior+')'
  update='StoredPage::Plain('+update+')'
 lines+=[f'public let set{prefix}:Function({store},Int,{record}):Result<{store},Diagnostic>=function(table:{store},index:Int,value:{record}):Result<{store},Diagnostic>{{',f' let checked:{record}=try get{prefix}(table,index);',f' branch when{{index/{lanes}==table->pages->count=>Result<{store},Diagnostic>::Ok({store}{{pages:table->pages,tail:replaceList<{record}>(table->tail,index%{lanes},value),count:table->count}}),else=>{{',f' let previous:{page}={prior};',f' let pages:Paged<{stored}>=try replaceItem<{stored}>(table->pages,index/{lanes},{update});',f' Result<{store},Diagnostic>::Ok({store}{{pages:pages,tail:table->tail,count:table->count}})',' }}','};']
 return '\n'.join(lines)+'\n'
def main():
 p=argparse.ArgumentParser();p.add_argument('--check',action='store_true');args=p.parse_args()
 for prefix,record,fields,lanes in [('Node','ForestNode','symbol slot start end rule left right split alternatives'.split(),16),('Item','ChartItem','slot origin node'.split(),16),('Token','Lexeme','kind text start end line column scalarStart scalarEnd endLine endColumn'.split(),16)]:
  target=ROOT/f'compiler/mgnc/src/{prefix}Storage/data.mgn';text=generate(prefix,record,fields,lanes)
  if args.check:assert target.read_text()==text
  else:target.parent.mkdir(parents=True,exist_ok=True);target.write_text(text)
 print('STORAGE_GENERATION_OK')
if __name__=='__main__':main()
