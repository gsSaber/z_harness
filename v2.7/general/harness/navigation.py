"""Bounded repository navigation. Only the injected container runner touches files."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import PurePosixPath

Runner = Callable[[list[str], int], tuple[int, str, str]]
NAVIGATE_DESCRIPTION = (
    "Read-only repository navigation. mode=search: literal git grep under path. "
    "mode=read: file SHA-256 and up to 100 numbered lines starting at line (1-based), query ignored. "
    "mode=go: query=Symbol or Type.Method for AST definitions, callers and possible "
    "implementations, or empty for package info. query=importers:./pkg or importers:module/pkg "
    "finds direct reverse imports including tests under path. mode=python: query=Symbol "
    "for AST definitions and calls. Paths are repository-relative. Narrow path to reduce noise. "
    "Missing language tools fall back to text search."
)

# The scripts are constants. User values travel only in positional arguments.
# Check every component inside the container, including symlinks in parent directories.
_BASE = r"""
set -o pipefail
export LC_ALL=C
unset CDPATH GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE
guard() {
    local p=. part
    local -a parts
    IFS=/ read -r -a parts <<< "$1"
    for part in "${parts[@]}"; do
        p="$p/$part"
        if [[ -L "$p" ]]; then echo 'Refused symbolic link' >&2; return 2; fi
    done
    [[ -d "$p" || -f "$p" ]] || { echo 'Not a regular file or directory' >&2; return 2; }
}
target=$1
query=$2
guard "$target" || exit 2
"""

_SEARCH = r"""
git --literal-pathspecs -c core.fsmonitor=false -c grep.fallbackToNoIndex=false \
    grep --no-color --no-textconv -n -I -F --untracked -e "$query" -- "$target" |
awk 'NR<=60 {print substr($0,1,420) (length($0)>420?" ...":"")}
     NR==61 {print "[more matches; narrow path or query]";exit}'
status=${PIPESTATUS[0]}
if [[ $status == 1 ]]; then echo "No literal matches"; exit 0; fi
[[ $status == 141 ]] && exit 0
exit "$status"
"""

_READ = r"""
[[ -f "$target" ]] || { echo 'read requires a file' >&2; exit 2; }
if [[ -s "$target" ]] && ! grep -Iq '' <"$target"; then
    echo 'Expected a readable text file' >&2
    exit 2
fi
if command -v sha256sum >/dev/null; then d=$(sha256sum <"$target") || exit 2
elif command -v shasum >/dev/null; then d=$(shasum -a 256 <"$target") || exit 2
else echo 'SHA-256 tool missing' >&2; exit 2; fi
printf '%s sha256=%s\n' "$target" "${d%% *}"
awk -v start="$3" 'NR>=start {
    printf "%6d  %s%s\n",NR,substr($0,1,500),(length($0)>500?" ...":"")
    if(NR==start+99)exit
} END{if (NR<start)print "[end of file]"}' <"$target"
"""

_PYTHON = r"""
python3 -I -S -B - "$target" "$query" <<'PY_AST'
import ast, os, sys
root, query = sys.argv[1:]
name = query.rsplit(".", 1)[-1]
seen = skipped = matches = 0
def files():
    if os.path.isfile(root):
        yield root
        return
    for parent, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in
                         ("venv", "node_modules", "__pycache__", "vendor") and
                         not os.path.islink(os.path.join(parent, d)))
        for f in sorted(names):
            if f.endswith((".py", ".pyi")):
                yield os.path.join(parent, f)
print("Python AST (name matches; dynamic dispatch and aliases are not resolved)")
for path in files():
    if seen >= 1800:
        print("[file limit reached; narrow path]")
        break
    seen += 1
    try:
        if os.path.islink(path) or not os.path.isfile(path) or os.path.getsize(path) > 1_500_000:
            skipped += 1
            continue
        with open(path, "rb") as f:
            src = f.read()
        tree = ast.parse(src, filename=path)
        lines = src.splitlines()
    except (OSError, ValueError, SyntaxError, RecursionError):
        skipped += 1
        continue
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name:
            kind = "definition"
        elif isinstance(n, ast.Call) and getattr(n.func, "attr", getattr(n.func, "id", "")) == name:
            kind = "call"
        elif isinstance(n, (ast.Import, ast.ImportFrom)) and any(a.name.split(".")[-1]==name for a in n.names):
            kind = "import"
        else:
            continue
        matches += 1
        print("%s:%d %s %s" % (path, n.lineno, kind, lines[n.lineno-1][:260].decode("utf8", "replace").strip()))
        if matches == 70:
            print("[match limit reached; narrow path]")
            sys.exit()
print("files=%d skipped=%d matches=%d" % (seen, skipped, matches))
PY_AST
"""

_GO_ENV = r"""
command -v go >/dev/null || { echo "Go tool unavailable" >&2; exit 127; }
export GOTOOLCHAIN=local GOENV=off GOFLAGS='' GOWORK=off GOPROXY=off GOSUMDB=off
export GOVCS='*:off' GOTELEMETRY=off
# A module at the selected package takes precedence over a parent go.work.
scope=$target
if [[ -f "$scope" ]]; then scope=$(dirname -- "$scope"); fi
"""

_PACKAGE = r"""
cd -P -- "$scope" || exit 2
go list -mod=readonly -e -f 'package {{.ImportPath}} ({{.Name}})
files: {{join .GoFiles " "}}
tests: {{join .TestGoFiles " "}} {{join .XTestGoFiles " "}}
imports: {{join .Imports " "}}
{{if .Error}}incomplete: {{.Error.Err}}{{end}}' . | cut -c 1-900
"""

_IMPORTERS = r"""
if [[ "$query" == . || "$query" == ./* ]]; then
    guard "$query" || exit 2
    pkg=$(cd -P -- "$query" && go list -mod=readonly -e -f '{{.ImportPath}}' .) || exit 3
else
    pkg=$query
fi
[[ -n "$pkg" ]] || exit 3
cd -P -- "$scope" || exit 2
printf 'Direct importers of %s under %s (current build tags; no go.work)\n' "$pkg" "$scope"
go list -mod=readonly -e -f '{{.ImportPath}}|{{join .Imports " "}}|{{join .TestImports " "}}|{{join .XTestImports " "}}|{{if .Error}}error{{end}}' ./... |
awk -F'|' -v pkg="$pkg" '
BEGIN{tag[2]="source"; tag[3]="test"; tag[4]="external-test"}
{ n++; if($5=="error")bad++
  for(i=2;i<=4;i++) if(index(" " $i " "," " pkg " ")){
    hits++; if(hits<=70)print $1 " [" tag[i] "]"
  }
}
END{printf "packages=%d incomplete=%d matches=%d\n", n,bad,hits;
    if(hits>70)print "[match limit reached]"}'
"""

# Build just a stdlib helper outside the worktree. Never import or execute
# code from the target repo. Repository Go files are parsed as data only.
_GO_SYMBOL = r"""
tmp=$(mktemp -d /tmp/harness-ast.XXXXXXXX) || exit 3
trap 'rm -f -- "$tmp/nav.go"; rmdir -- "$tmp"' EXIT
cat > "$tmp/nav.go" <<'GO_AST'
package main

import (
    "fmt"
    "go/ast"
    "go/parser"
    "go/token"
    "os"
    "path/filepath"
    "sort"
    "strings"
)

type location struct { at, name string }
func base(e ast.Expr) string {
    switch x:=e.(type) {
    case *ast.Ident: return x.Name
    case *ast.StarExpr: return base(x.X)
    case *ast.SelectorExpr: return x.Sel.Name
    case *ast.ParenExpr: return base(x.X)
    case *ast.IndexExpr: return base(x.X)
    case *ast.IndexListExpr: return base(x.X)
    }
    return ""
}
func main() {
    if err:=os.Chdir(os.Args[1]);err!=nil{panic(err)}
    scope,query:=os.Args[2],os.Args[3]
    parts:=strings.Split(query,".")
    name:=parts[len(parts)-1]
    fmt.Println("Go AST (syntactic name matches; includes inactive files; method names alone do not prove interface satisfaction)")
    var declarations, calls []string
    var interfaces [][]string
    methods:=map[string]map[string]location{}
    seen,skip:=0,0
    err:=filepath.Walk(scope,func(path string,info os.FileInfo,err error)error{
        if err!=nil{skip++;return nil}
        if info.IsDir(){
            if path!=scope && (strings.HasPrefix(info.Name(),".") || info.Name()=="vendor" || info.Name()=="node_modules"){return filepath.SkipDir}
            return nil
        }
        if !info.Mode().IsRegular() || !strings.HasSuffix(info.Name(),".go"){return nil}
        if seen>=1800{return fmt.Errorf("file limit reached; narrow path")}
        seen++
        if info.Size()>1500000{skip++;return nil}
        fs:=token.NewFileSet()
        f,err:=parser.ParseFile(fs,path,nil,parser.SkipObjectResolution)
        if err!=nil{skip++;return nil}
        at:=func(n ast.Node)string{return fmt.Sprintf("%s:%d",path,fs.Position(n.Pos()).Line)}
        for _,d:=range f.Decls{
            switch x:=d.(type){
            case *ast.FuncDecl:
                receiver:=""
                if x.Recv!=nil && len(x.Recv.List)>0 {
                    receiver=base(x.Recv.List[0].Type)
                    id:=filepath.Dir(path)+":"+f.Name.Name+"."+receiver
                    if methods[id]==nil{methods[id]=map[string]location{}}
                    methods[id][x.Name.Name]=location{at(x),receiver}
                }
                if x.Name.Name==name && (len(parts)==1 || receiver==parts[0] || f.Name.Name==parts[0]){
                    prefix:="";if receiver!=""{prefix=receiver+"."}
                    declarations=append(declarations,at(x)+" func "+prefix+name)
                }
            case *ast.GenDecl:
                for _,s:=range x.Specs{
                    switch spec:=s.(type){
                    case *ast.TypeSpec:
                        if spec.Name.Name==name{declarations=append(declarations,at(spec)+" type "+name)}
                        if iface,ok:=spec.Type.(*ast.InterfaceType);ok{
                            var need []string
                            for _,field:=range iface.Methods.List{
                                for _,id:=range field.Names{
                                    need=append(need,id.Name)
                                    if id.Name==name{declarations=append(declarations,at(id)+" interface method "+spec.Name.Name+"."+name)}
                                }
                            }
                            if spec.Name.Name==name && len(need)>0{interfaces=append(interfaces,need)}
                        }
                    case *ast.ValueSpec:
                        for _,id:=range spec.Names{if id.Name==name{declarations=append(declarations,at(id)+" "+x.Tok.String()+" "+name)}}
                    }
                }
            }
        }
        caller:="package initializer"
        for _,d:=range f.Decls{
            caller="package initializer"
            if fn,ok:=d.(*ast.FuncDecl);ok{caller=fn.Name.Name}
            ast.Inspect(d,func(n ast.Node)bool{
                if call,ok:=n.(*ast.CallExpr);ok && base(call.Fun)==name && len(calls)<71{
                    calls=append(calls,at(call)+" call "+name+" in "+caller)
                }
                return true
            })
        }
        return nil
    })
    if err!=nil{fmt.Println("[incomplete]",err)}
    var impl []string
    for _,need:=range interfaces{
        for _,have:=range methods{
            matched:=true
            for _,n:=range need{if _,ok:=have[n];!ok{matched=false;break}}
            if matched{m:=have[need[0]];impl=append(impl,m.at+" possible implementation "+m.name+" of "+name+" (direct method names only)")}
        }
    }
    sort.Strings(impl)
    for _,group:=range [][]string{declarations,impl,calls}{
        for i,s:=range group{if i==35{fmt.Println("[more matches; narrow path]");break};fmt.Println(s)}
    }
    fmt.Printf("files=%d skipped=%d\n",seen,skip)
}
GO_AST
root=$PWD
(cd "$tmp" && GO111MODULE=off CGO_ENABLED=0 go run nav.go "$root" "$target" "$query")
"""


def _path(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 1024
        or not value.isprintable()
    ):
        raise ValueError("expected a printable repository-relative path")
    path = PurePosixPath(value)
    if path.is_absolute() or any(p == ".." or p.lower() == ".git" for p in path.parts):
        raise ValueError("outside the allowed working tree")
    # Prefix a literal ./ to keep option-like names out of tool option parsing.
    return "." if not path.parts else "./" + str(path)


def navigate(
    run: Runner, query: str, path: str = ".", mode: str = "search", line: int = 1
) -> str:
    """Return concise evidence or an explicit error; no host filesystem access."""
    try:
        target = _path(path)
    except ValueError as exc:
        return f"Invalid path: {exc}"
    if (
        not isinstance(query, str)
        or len(query) > 1024
        or any(c in query for c in "\x00\r\n")
    ):
        return "Invalid query: expected a single line of at most 1024 characters"
    if type(line) is not int or not 1 <= line <= 10**8:
        return "Invalid line: use a 1-based integer"

    def execute(script: str, q: str = query, timeout: int = 20) -> tuple[int, str]:
        command = [
            "bash",
            "--noprofile",
            "--norc",
            "-p",
            "-c",
            _BASE + script,
            "navigate",
            target,
            q,
            str(line),
        ]
        code, out, err = run(command, timeout)
        if mode == "evidence":
            # The bounded grep already caps line count and length. Keep its
            # exact stdout for citations, without stderr or display clipping.
            return code, out if not code else ""
        text = out.rstrip()
        if err.strip():
            text += ("\n" if text else "") + err.strip()[:1100]
        if len(text) > 12000:
            text = text[:12000] + "\n[output limited; narrow the query]"
        return code, text

    def display(result: tuple[int, str]) -> str:
        code, text = result
        return f"Navigation failed ({code}): {text}" if code else text

    if mode == "read":
        return display(execute(_READ))
    if mode == "evidence":
        return execute(_SEARCH)[1] if query else ""
    if mode == "search":
        return (
            display(execute(_SEARCH)) if query else "Provide a non-empty literal query"
        )
    if mode not in ("python", "go"):
        return "Unknown navigation mode. Use search, read, python, or go."

    term = query
    if mode == "go" and query.startswith("importers:"):
        term = query.partition(":")[2].strip()
        try:
            _path(term)
        except ValueError:
            return "Invalid import path"
        if not re.fullmatch(r"[\w.+~/-]+", term):
            return "Invalid import path"
        result = execute(_GO_ENV + _IMPORTERS, term)
    elif mode == "go" and not query:
        result = execute(_GO_ENV + _PACKAGE)
        term = "package "
    else:
        if not all(part.isidentifier() for part in query.split(".")):
            return "Provide a symbol, e.g. Process or Server.Process"
        term = query.rsplit(".", 1)[-1]
        if mode == "go":
            summary = execute(_GO_ENV + _PACKAGE)
            result = (
                summary
                if summary[0] in (2, 127)
                else execute(_GO_ENV + _GO_SYMBOL, timeout=40)
            )
            if result[0] == 0:
                return (display(summary) + "\n" + result[1])[:15000]
        else:
            result = execute(_PYTHON)
    if not result[0] or result[0] == 2:
        return display(result)
    fallback = term.removeprefix("./")
    if fallback in ("", "."):
        fallback = "import "
    return (
        f"{mode} view incomplete ({result[1][:300]}). Literal search fallback:\n"
        + display(execute(_SEARCH, fallback))
    )
