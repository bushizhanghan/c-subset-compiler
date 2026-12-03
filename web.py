#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""csub 网页版 —— 粘贴代码，看诊断。

零依赖（只用 Python 标准库），一条命令启动：

    python web.py                # 默认 http://127.0.0.1:8777
    python web.py --port 9000    # 换端口
    python web.py --open         # 启动后自动打开浏览器

它是 csub.py 的薄包装：复用同一套 preprocess/lexer/parser/semantic，
不重复实现任何诊断逻辑。
"""
import argparse
import json
import os
import sys
import threading
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "src"))
# tools/ 里的 codegen 供 /api/run 真实编译用
sys.path.insert(0, os.path.join(HERE, "tools"))

from lexer import tokenize, LexError          # noqa: E402
from parser import parse, ParseError          # noqa: E402
from semantic import analyze, Diag            # noqa: E402
from preprocess import preprocess             # noqa: E402

MAX_SRC = 200_000          # 200KB，防止误粘贴大文件把内存打满
CM_DIR = os.path.join(getattr(sys, "_MEIPASS", HERE), "cm")   # 编辑器静态资源（CodeMirror）


def check_text(raw):
    """跑完整前端，返回结构化结果。

    和 csub.py 的 collect_diags 是同一套流程，
    只是输入从文件变成字符串、输出从文本变成 dict。
    """
    if len(raw) > MAX_SRC:
        return {
            "ok": False,
            "diags": [{"level": "error", "code": "E0", "line": 0, "col": 0,
                       "msg": "代码超过 200KB，请精简后再试", "hint": ""}],
            "notes": [], "stage": "io",
        }

    pr = preprocess(raw)
    notes = []
    if pr.includes:
        notes.append("忽略了 %d 个头文件包含：%s"
                     % (len(pr.includes), ", ".join(pr.includes)))
    obj = [n for n, m in pr.macros.items() if not m.is_function_like]
    fun = [n for n, m in pr.macros.items() if m.is_function_like]
    if obj:
        notes.append("展开了 %d 个常量宏：%s"
                     % (len(obj), ", ".join(obj[:8])
                        + ("..." if len(obj) > 8 else "")))
    if fun:
        notes.append("展开了 %d 个函数宏：%s"
                     % (len(fun), ", ".join(fun[:8])
                        + ("..." if len(fun) > 8 else "")))
    for ln, why in pr.unsupported:
        notes.append("第 %d 行未处理：%s" % (ln, why))

    src = pr.text

    def pack(diags, stage):
        out = []
        for d in diags:
            out.append({
                "level": d.level,
                "code": d.code,
                "line": pr.to_orig_line(d.line),
                "col": d.col,
                "msg": d.msg,
                "hint": d.hint or "",
            })
        out.sort(key=lambda x: (x["line"], x["col"]))
        n_err = sum(1 for x in out if x["level"] == "error")
        return {"ok": n_err == 0, "diags": out, "notes": notes,
                "stage": stage}

    try:
        tokenize(src)
    except LexError as e:
        return pack([Diag("error", "LEX", e.line, e.col, e.msg)], "lex")

    try:
        prog = parse(src)
    except ParseError as e:
        return pack([Diag("error", "SYN", e.line, e.col, e.msg)], "parse")

    syn = [Diag("error", "SYN", e.line, e.col, e.msg)
           for e in getattr(prog, "errors", [])]
    sem = analyze(prog, includes=pr.includes)
    return pack(syn + sem, "semantic")


def get_ir(raw):
    """生成三地址码（可选功能，坏了不影响主流程）。"""
    try:
        from ir import ir_to_text
        pr = preprocess(raw)
        prog = parse(pr.text)
        return ir_to_text(prog)
    except Exception as e:
        return "; 无法生成 IR：%s: %s" % (type(e).__name__, e)


def get_asm(raw):
    """csub 生成的 x86-64 汇编（Intel 语法）。"""
    try:
        from codegen import compile_source, CodegenError
    except Exception as e:                      # 打包环境缺依赖时也要能解释
        return {"ok": False, "asm": "", "funcs": [],
                "error": "代码生成器不可用：%s" % e}
    try:
        asm_text, funcs = compile_source(raw)
    except CodegenError as e:
        return {"ok": False, "asm": "", "funcs": [], "error": str(e)}
    except Exception as e:
        return {"ok": False, "asm": "", "funcs": [],
                "error": "%s: %s" % (type(e).__name__, e)}
    return {"ok": True, "asm": asm_text, "funcs": list(funcs or []),
            "error": ""}


def get_disasm(raw):
    """汇编成目标文件后反汇编，展示真正执行的机器码。"""
    import shutil
    import subprocess
    import tempfile

    got = get_asm(raw)
    if not got["ok"]:
        return {"ok": False, "text": "", "error": got["error"]}

    work = tempfile.mkdtemp(prefix="csubdis_")
    try:
        s_path = os.path.join(work, "prog.s")
        o_path = os.path.join(work, "prog.o")
        with open(s_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(got["asm"])
        r = subprocess.run(
            ["gcc", "-O0", "-c", "-o", o_path, s_path],
            capture_output=True, timeout=120,
            creationflags=subprocess.CREATE_NO_WINDOW)
        if r.returncode != 0:
            msg = (r.stdout + r.stderr).decode("utf-8", "replace").strip()
            return {"ok": False, "text": "", "error": msg[-1500:]}
        r = subprocess.run(
            ["objdump", "-d", "-Mintel", o_path],
            capture_output=True, timeout=120,
            creationflags=subprocess.CREATE_NO_WINDOW)
        if r.returncode != 0:
            msg = (r.stdout + r.stderr).decode("utf-8", "replace").strip()
            return {"ok": False, "text": "",
                    "error": "objdump 失败：%s" % msg[-800:]}
        text = r.stdout.decode("utf-8", "replace").replace("\r\n", "\n")
        # 只保留 .text 段，去掉 objdump 的文件头
        cut = text.find("Disassembly of section .text:")
        if cut >= 0:
            text = text[cut:]
        return {"ok": True, "text": text.strip("\n"), "error": ""}
    except FileNotFoundError as e:
        return {"ok": False, "text": "", "error": "找不到工具：%s" % e}
    except subprocess.TimeoutExpired:
        return {"ok": False, "text": "", "error": "反汇编超时"}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_code(raw, stdin_data, timeout=8):
    """真实编译并运行：codegen -> gcc 汇编链接 -> 带输入执行。

    返回 dict：
      ok        程序是否跑完（编译失败/超时都是 False）
      stage     semantic / codegen / build / run
      stdout    程序输出
      stderr    编译器/运行期错误
      exit      退出码（跑完才有）
      diags     语义检查结果（编译前先查一遍，有 ERROR 直接拒绝）
    """
    import subprocess
    import tempfile
    import shutil

    # 1) 先跑语义检查：有 ERROR 就拒绝编译（和 csub.py 行为一致）
    result = check_text(raw)
    has_error = any(d["level"] == "error" for d in result["diags"])
    if has_error:
        return {"ok": False, "stage": "semantic", "stdout": "",
                "stderr": "代码有错误，先修好再运行", "exit": None,
                "diags": result["diags"]}

    workdir = tempfile.mkdtemp(prefix="csubrun_")
    try:
        s_path = os.path.join(workdir, "prog.s")
        exe_path = os.path.join(workdir, "prog.exe")

        # 2) 生成汇编（直接用 compile_source 的文本接口，
        #    免去临时 .c 文件和子进程开销）
        try:
            from codegen import compile_source, CodegenError
        except ImportError:
            from codegen import compile_source, CodegenError
        try:
            # compile_source 返回 (asm文本, 函数名列表)
            asm_text, _funcs = compile_source(raw)
        except CodegenError as e:
            return {"ok": False, "stage": "codegen", "stdout": "",
                    "stderr": str(e), "exit": None,
                    "diags": result["diags"]}
        except Exception as e:
            return {"ok": False, "stage": "codegen", "stdout": "",
                    "stderr": "代码生成失败：%s" % e, "exit": None,
                    "diags": result["diags"]}
        with open(s_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(asm_text)

        # 3) 汇编链接（gcc 带 CRT）
        r = subprocess.run(
            ["gcc", "-O0", "-o", exe_path, s_path],
            capture_output=True, timeout=120,
            creationflags=subprocess.CREATE_NO_WINDOW)
        if r.returncode != 0:
            msg = (r.stdout.decode("utf-8", "replace")
                   + r.stderr.decode("utf-8", "replace")).strip()
            return {"ok": False, "stage": "build", "stdout": "",
                    "stderr": msg[-2000:] or "gcc 汇编/链接失败",
                    "exit": None, "diags": result["diags"]}

        # 4) 带输入运行，限时防死循环
        try:
            inp = stdin_data.encode("utf-8") if stdin_data else b""
            r = subprocess.run([exe_path], input=inp,
                               capture_output=True, timeout=timeout,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            out = r.stdout.decode("utf-8", "replace")
            err = r.stderr.decode("utf-8", "replace")
            code = r.returncode
            # Windows 退出码按有符号解释（0xC0000005 -> 访问违例）
            if code < 0:
                code_u = code & 0xFFFFFFFF
                if code_u == 0xC0000005:
                    err += "\n[运行期] 访问违例（段错误）：越界/空指针"
                elif code_u == 0xC0000094:
                    err += "\n[运行期] 整数除零"
                elif code_u == 0xC00000FD:
                    err += "\n[运行期] 栈溢出（可能是无限递归）"
                else:
                    err += "\n[运行期] 异常退出，代码 0x%08X" % code_u
            return {"ok": True, "stage": "run", "stdout": out,
                    "stderr": err, "exit": code & 0xFF,
                    "diags": result["diags"]}
        except subprocess.TimeoutExpired:
            return {"ok": False, "stage": "run",
                    "stdout": "", "stderr":
                    "运行超时（>%ds，可能是死循环）" % timeout,
                    "exit": None, "diags": result["diags"]}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


PAGE = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>csub · C 子集编译器</title>
<link rel="stylesheet" href="/cm/codemirror.min.css">
<link rel="stylesheet" href="/cm/dialog.min.css">
<style>
/* ── tokens ─────────────────────────────────────────────────────────── */
:root{
  --bg:#0a0d12; --bg-2:#10141b; --bg-3:#151a22; --bg-4:#1b212b;
  --line:#212833; --line-2:#2c3542;
  --text:#e6ebf2; --text-2:#9ba7b7; --text-3:#687384;
  --blue:#4d8dff; --violet:#8b6cff; --cyan:#3dd6d0;
  --err:#ff6b6b; --warn:#f2b45c; --ok:#4ade80;
  --ui:"Inter","Segoe UI Variable Text","Segoe UI",system-ui,-apple-system,
       "PingFang SC","Microsoft YaHei",sans-serif;
  --mono:"JetBrains Mono","Cascadia Mono","Cascadia Code",Consolas,
         "SF Mono",Menlo,monospace;
}
*{box-sizing:border-box;margin:0;padding:0}
html,body{height:100%}
body{
  color:var(--text);font:13px/1.5 var(--ui);
  -webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility;
  display:grid;grid-template-rows:52px minmax(0,1fr) 28px;
  height:100vh;overflow:hidden;
  background:
    radial-gradient(900px 420px at 12% -8%, rgba(77,141,255,.20), transparent 64%),
    radial-gradient(760px 360px at 88% -12%, rgba(139,108,255,.17), transparent 62%),
    var(--bg);
}
button{font:inherit;color:inherit;background:none;border:0;cursor:pointer}
svg{display:block}
/* ── 背景层：鼠标聚光 / 光晕 / 网格 / 噪点 ──────────────────────────── */
.bg{position:fixed;inset:0;z-index:0;pointer-events:none;overflow:hidden}
.orb{position:absolute;border-radius:50%;filter:blur(90px);will-change:transform}
.orb-1{width:520px;height:520px;left:-120px;top:-170px;
  background:radial-gradient(circle,rgba(52,116,255,.95),rgba(46,110,255,0) 70%);animation:drift1 26s ease-in-out infinite}
.orb-2{width:460px;height:460px;right:-140px;top:-130px;
  background:radial-gradient(circle,rgba(134,96,255,.9),rgba(126,90,255,0) 70%);animation:drift2 32s ease-in-out infinite}
.orb-3{width:640px;height:640px;left:16%;bottom:-340px;
  background:radial-gradient(circle,rgba(26,196,220,.68),rgba(24,190,214,0) 72%);animation:drift3 38s ease-in-out infinite}
.orb-4{width:380px;height:380px;right:4%;bottom:-200px;
  background:radial-gradient(circle,rgba(255,102,168,.55),rgba(255,96,162,0) 72%);
  animation:drift2 44s ease-in-out infinite reverse}
.grid{position:absolute;inset:-2px;
  background-image:
    linear-gradient(rgba(130,165,235,.055) 1px,transparent 1px),
    linear-gradient(90deg,rgba(130,165,235,.055) 1px,transparent 1px);
  background-size:46px 46px;
  background-position:calc(var(--mx,0px) * .012) calc(var(--my,0px) * .012);
  -webkit-mask-image:radial-gradient(1200px 720px at 50% 0%,#000 18%,transparent 78%);
  mask-image:radial-gradient(1200px 720px at 50% 0%,#000 18%,transparent 78%);
}
.noise{position:absolute;inset:0;opacity:.03;mix-blend-mode:overlay;
  background-image:url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='120' height='120'><filter id='n'><feTurbulence type='fractalNoise' baseFrequency='.85' numOctaves='2'/></filter><rect width='120' height='120' filter='url(%23n)'/></svg>")}
.watermark{position:absolute;right:24px;bottom:-52px;font:800 200px/1 var(--mono);
  color:rgba(150,180,255,.05);letter-spacing:-10px;user-select:none}
.cursor-light,.cursor-core{
  position:fixed;left:0;top:0;border-radius:50%;pointer-events:none;z-index:6;
  opacity:0;transition:opacity .35s ease;will-change:transform;
}
.cursor-light{width:760px;height:760px;margin:-380px 0 0 -380px;
  filter:blur(42px);
  background:radial-gradient(circle,rgba(118,168,255,.22),rgba(122,122,255,.10) 46%,rgba(20,40,90,0) 72%)}
.cursor-core{display:none}
body.has-cursor .cursor-light{opacity:1}
@keyframes drift1{0%,100%{transform:translate3d(0,0,0)}50%{transform:translate3d(60px,40px,0)}}
@keyframes drift2{0%,100%{transform:translate3d(0,0,0)}50%{transform:translate3d(-50px,60px,0)}}
@keyframes drift3{0%,100%{transform:translate3d(0,0,0)}50%{transform:translate3d(40px,-52px,0)}}
@keyframes corePulse{0%{filter:brightness(1)}28%{filter:brightness(2.4)}100%{filter:brightness(1)}}
/* ── top bar ────────────────────────────────────────────────────────── */
.topbar{
  position:relative;display:flex;align-items:center;gap:12px;padding:0 14px;z-index:3;
  background:linear-gradient(180deg,rgba(255,255,255,.05),rgba(255,255,255,.012)),rgba(10,13,18,.7);
  backdrop-filter:blur(16px) saturate(120%);-webkit-backdrop-filter:blur(16px) saturate(120%);
  border-bottom:1px solid var(--line);
}
.topbar::after{
  content:"";position:absolute;left:0;right:0;bottom:-1px;height:1px;
  background:linear-gradient(90deg,transparent,rgba(77,141,255,.65),rgba(139,108,255,.55),transparent);
  opacity:.55;pointer-events:none;
}
.brand{display:flex;align-items:center;gap:9px;min-width:0}
.logo{
  width:27px;height:27px;border-radius:8px;flex:0 0 27px;display:grid;place-items:center;
  background:linear-gradient(145deg,#5a94ff,#7b5cff 70%);
  color:#fff;font:700 10px var(--mono);letter-spacing:-.5px;
  box-shadow:0 0 0 1px rgba(255,255,255,.12) inset,0 4px 14px rgba(77,141,255,.35);
}
.brand b{font:600 14.5px/1 var(--ui);letter-spacing:.2px}
.ver{
  font:500 10px var(--mono);color:#9fb2cc;
  border:1px solid rgba(120,150,200,.28);border-radius:4px;padding:2px 5px;
  background:rgba(90,130,220,.10);
}
.tag{color:var(--text-3);font-size:12px;padding-left:11px;margin-left:2px;
  border-left:1px solid var(--line)}
.grow{flex:1}
.actions{display:flex;align-items:center;gap:6px}
.vdiv{width:1px;height:18px;background:var(--line);margin:0 4px}
.btn{
  display:inline-flex;align-items:center;gap:6px;height:30px;padding:0 11px;
  border:1px solid var(--line-2);border-radius:6px;
  background:linear-gradient(180deg,rgba(255,255,255,.05),rgba(255,255,255,.015)),var(--bg-3);
  color:var(--text-2);font:500 12.5px var(--ui);
  transition:background .12s,border-color .12s,color .12s,box-shadow .12s;
}
.btn svg{width:14px;height:14px;fill:none;stroke:currentColor;stroke-width:1.7;
  stroke-linecap:round;stroke-linejoin:round}
.btn:hover{color:var(--text);border-color:#3d475a;box-shadow:0 2px 10px rgba(0,0,0,.25)}
.btn:active{transform:translateY(.5px)}
.btn:focus-visible{outline:2px solid var(--blue);outline-offset:1px}
.btn.ghost{background:transparent;border-color:transparent;color:var(--text-3)}
.btn.ghost:hover{background:rgba(255,255,255,.05);color:var(--text)}
.btn.primary{
  background:linear-gradient(160deg,#5a94ff,#7b5cff);border-color:transparent;
  color:#07111f;font-weight:700;box-shadow:0 3px 16px rgba(90,130,255,.32);
}
.btn.primary:hover{filter:brightness(1.06);box-shadow:0 4px 20px rgba(110,140,255,.42)}
.btn kbd{font:700 9.5px var(--mono);padding:2px 4px;border-radius:3px;
  background:rgba(5,20,40,.20);opacity:.85}
/* ── workbench ──────────────────────────────────────────────────────── */
header,main,footer{position:relative;z-index:2}
main{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);
  min-height:0;background:transparent;gap:1px}
.pane + .pane{border-left:1px solid var(--line)}
.pane{display:flex;flex-direction:column;min-width:0;min-height:0;
  background:linear-gradient(180deg,rgba(255,255,255,.025),rgba(255,255,255,0) 140px),rgba(12,15,21,.5);
  backdrop-filter:blur(18px) saturate(115%);-webkit-backdrop-filter:blur(18px) saturate(115%)}
.pane-head{
  height:36px;flex:0 0 36px;display:flex;align-items:center;gap:9px;
  padding:0 12px;border-bottom:1px solid var(--line);
  background:linear-gradient(180deg,rgba(255,255,255,.025),transparent);
}
.file{display:flex;align-items:center;gap:7px;font:500 12.5px var(--mono);color:var(--text-2)}
.file .dot{width:6px;height:6px;border-radius:50%;background:var(--blue);
  box-shadow:0 0 8px rgba(77,141,255,.8)}
.head-right{margin-left:auto;display:flex;align-items:center;gap:8px;
  font:400 11.5px var(--mono);color:var(--text-3)}
.head-right .lang{color:#9fc0ff}
.head-right .sep{color:#39414d}
/* ── editor (CodeMirror) ─────────────────────────────────────────────── */
.editor{position:relative;flex:1;display:flex;min-height:0;background:rgba(0,0,0,.18)}
.cmhost{position:relative;flex:1;min-width:0;overflow:hidden}
.cm-ph{position:absolute;left:58px;top:11px;pointer-events:none;z-index:1;
  font:400 13px/22px var(--mono);color:#5a6473;white-space:pre-line}
.cm-ph.off{display:none}
.CodeMirror{height:100%;background:transparent;color:var(--text);
  font:400 13px/22px var(--mono);padding:10px 0 30px}
.CodeMirror-scroll{min-width:100%}
.CodeMirror-gutters{background:transparent;border-right:0;padding-right:4px}
.CodeMirror-linenumber{color:#485263;font-size:12px;padding:0 9px 0 6px}
.CodeMirror-activeline-gutter .CodeMirror-linenumber{color:#cfd9e6}
.CodeMirror-gutter.marks{width:12px}
.CodeMirror-gutter-wrapper .gm{width:5px;height:5px;border-radius:50%;margin:8px 0 0 4px}
.CodeMirror-gutter-wrapper .gm.err{background:var(--err);box-shadow:0 0 7px rgba(255,107,107,.75)}
.CodeMirror-gutter-wrapper .gm.warn{background:var(--warn);box-shadow:0 0 7px rgba(242,180,92,.6)}
.cm-s-csub .CodeMirror-cursor{border-left:2px solid #8ab6ff}
.cm-s-csub .CodeMirror-selected{background:rgba(77,141,255,.24)}
.cm-s-csub.CodeMirror-focused .CodeMirror-selected{background:rgba(77,141,255,.30)}
.cm-s-csub .CodeMirror-activeline-background{
  background:linear-gradient(90deg,rgba(77,141,255,.10),rgba(77,141,255,.02))}
.cm-s-csub .CodeMirror-matchingbracket{color:#9ecb7a!important;border-bottom:1px solid #9ecb7a}
.cm-s-csub .cm-keyword{color:#c792ea}
.cm-s-csub .cm-type,.cm-s-csub .cm-builtin,.cm-s-csub .cm-variable-3{color:#56b6c2}
.cm-s-csub .cm-number{color:#d8a06a}
.cm-s-csub .cm-string,.cm-s-csub .cm-string-2{color:#9ecb7a}
.cm-s-csub .cm-comment{color:#5c6673;font-style:italic}
.cm-s-csub .cm-def,.cm-s-csub .cm-variable-2{color:#61afef}
.cm-s-csub .cm-operator{color:#8b98ab}
.cm-s-csub .cm-meta,.cm-s-csub .cm-preprocessor{color:#d9a0a0}
.cm-s-csub .cm-variable{color:#dfe6f0}
.cm-s-csub .cm-bracket{color:#7f8ea3}
.CodeMirror-dialog{background:#10151d;border-top:1px solid var(--line);padding:7px 10px;
  font:12px var(--mono);color:var(--text-2);display:flex;align-items:center;gap:8px}
.CodeMirror-dialog input{background:rgba(255,255,255,.05);border:1px solid var(--line-2);
  border-radius:5px;color:var(--text);font:12px var(--mono);padding:4px 7px;outline:0;flex:1}
.CodeMirror-dialog button{background:transparent;border:1px solid var(--line-2);border-radius:5px;
  color:var(--text-3);font:11px var(--ui);padding:3px 8px;cursor:pointer}
.CodeMirror-search-hint{color:var(--text-3);font-size:11px}
.view::-webkit-scrollbar,#run-stdin::-webkit-scrollbar,
.CodeMirror-vscrollbar::-webkit-scrollbar,.CodeMirror-hscrollbar::-webkit-scrollbar{
  width:11px;height:11px}
.view::-webkit-scrollbar-thumb,#run-stdin::-webkit-scrollbar-thumb,
.CodeMirror-vscrollbar::-webkit-scrollbar-thumb,
.CodeMirror-hscrollbar::-webkit-scrollbar-thumb{background:#2b343f;border-radius:6px;
  border:3px solid transparent;background-clip:content-box}
.view::-webkit-scrollbar-thumb:hover,#run-stdin::-webkit-scrollbar-thumb:hover,
.CodeMirror-vscrollbar::-webkit-scrollbar-thumb:hover,
.CodeMirror-hscrollbar::-webkit-scrollbar-thumb:hover{background:#3a4552;background-clip:content-box}
.view::-webkit-scrollbar-track,.CodeMirror-vscrollbar::-webkit-scrollbar-track{background:transparent}
/* ── inspector ──────────────────────────────────────────────────────── */
.tabs{
  height:37px;flex:0 0 37px;display:flex;align-items:stretch;gap:1px;
  padding:0 8px;border-bottom:1px solid var(--line);overflow-x:auto;scrollbar-width:none;
  background:linear-gradient(180deg,rgba(255,255,255,.025),transparent);
}
.tabs::-webkit-scrollbar{display:none}
.tab{
  position:relative;display:inline-flex;align-items:center;gap:7px;padding:0 11px;
  color:var(--text-3);font:500 12.5px var(--ui);white-space:nowrap;
}
.tab:hover{color:var(--text-2)}
.tab.on{color:var(--text);font-weight:600}
.tab.on::after{
  content:"";position:absolute;left:8px;right:8px;bottom:-1px;height:2px;border-radius:2px 2px 0 0;
  background:linear-gradient(90deg,var(--blue),var(--violet));
  box-shadow:0 0 12px rgba(100,140,255,.55);
}
.tab:focus-visible{outline:2px solid var(--blue);outline-offset:-3px}
.tab .cnt{min-width:17px;height:16px;padding:0 5px;border-radius:9px;
  background:var(--bg-4);color:var(--text-2);font:600 10px/16px var(--mono);text-align:center}
.tab .cnt.err{background:rgba(255,107,107,.15);color:#ff9c9c}
.tab .cnt:empty{display:none}
.chev{display:inline-flex;align-items:center;color:#3c4654;font-size:13px;padding:0 1px}
.tabsep{width:1px;align-self:center;height:14px;background:var(--line-2);margin:0 5px}
.views{flex:1;min-height:0;position:relative}
.view{display:none;height:100%;overflow-y:auto;padding:14px}
body[data-view="diag"] #out{display:block}
body[data-view="run"] #runview{display:flex;flex-direction:column;gap:10px;padding:12px;overflow:hidden}
body[data-view="ir"] #irview{display:flex;flex-direction:column;padding:0;overflow:hidden}
body[data-view="asm"] #asmview{display:flex;flex-direction:column;padding:0;overflow:hidden}
body[data-view="disasm"] #disview{display:flex;flex-direction:column;padding:0;overflow:hidden}
/* code panes shared */
.pane-tool{
  display:flex;align-items:center;gap:8px;padding:8px 12px;
  border-bottom:1px solid var(--line);background:rgba(255,255,255,.015);flex:0 0 auto;
}
.chip{
  display:inline-flex;align-items:center;height:21px;padding:0 8px;border-radius:5px;
  font:600 10.5px var(--mono);letter-spacing:.2px;
  border:1px solid rgba(120,150,200,.22);background:rgba(90,130,220,.10);color:#a8c2e8;
}
.chip.alt{border-color:rgba(139,108,255,.25);background:rgba(139,108,255,.10);color:#c3b2f5}
.pane-tool .muted{margin-left:auto;font:400 11px var(--mono);color:var(--text-3)}
.seg{display:inline-flex;padding:2px;border-radius:6px;background:rgba(255,255,255,.04);
  border:1px solid var(--line);gap:2px}
.seg button{height:22px;padding:0 10px;border-radius:4px;font:500 11px var(--ui);color:var(--text-3)}
.seg button.on{background:rgba(90,130,220,.20);color:#cfe0ff;box-shadow:0 0 0 1px rgba(120,160,255,.25) inset}
.codebox{
  flex:1;min-height:0;overflow:auto;background:rgba(0,0,0,.22);
  font:400 12.5px/1.75 var(--mono);
}
.codebox .ln{display:flex;min-width:max-content}
.codebox .no{
  flex:0 0 46px;text-align:right;padding-right:12px;color:#414b5a;user-select:none;
  border-right:1px solid rgba(255,255,255,.035);margin-right:12px;
}
.codebox .tx{white-space:pre;padding-right:24px}
.codebox .ln:hover{background:rgba(255,255,255,.025)}
/* asm colors */
.a-c{color:#5b6673;font-style:italic}
.a-d{color:#b48ef0}
.a-l{color:#e0b166}
.a-m{color:#61afef}
.a-r{color:#56b6c2}
.a-n{color:#d8a06a}
.a-p{color:#c792ea}
.a-s{color:#9ecb7a}
/* disasm */
.ds-addr{color:#5e6b7d}
.ds-bytes{color:#46505e}
/* ── diagnostics ────────────────────────────────────────────────────── */
.diag-sum{display:flex;align-items:center;gap:8px;padding:0 1px 11px;
  color:var(--text-3);font-size:11.5px}
.pill{display:inline-flex;align-items:center;height:20px;padding:0 8px;border-radius:4px;
  font:600 11px var(--ui)}
.pill.err{background:rgba(255,107,107,.13);color:#ff9c9c;box-shadow:0 0 0 1px rgba(255,107,107,.18) inset}
.pill.warn{background:rgba(242,180,92,.13);color:#f3c47e;box-shadow:0 0 0 1px rgba(242,180,92,.16) inset}
.diag-list{display:flex;flex-direction:column;gap:7px}
.row{
  display:flex;gap:11px;padding:11px 13px;border:1px solid var(--line);border-radius:8px;
  background:linear-gradient(180deg,rgba(255,255,255,.035),rgba(255,255,255,.012));
  cursor:pointer;transition:border-color .12s,box-shadow .12s,transform .12s;
  position:relative;overflow:hidden;
}
/* 卡片聚光：跟着指针走的高光，模拟「鼠标聚焦」 */
.row::after{
  content:"";position:absolute;inset:0;pointer-events:none;opacity:0;
  transition:opacity .18s ease;
  background:radial-gradient(240px circle at var(--rx,50%) var(--ry,50%),
    rgba(120,165,255,.16),rgba(120,165,255,.05) 45%,transparent 72%);
}
.row:hover::after{opacity:1}
.row:hover{border-color:#3a4557;box-shadow:0 6px 20px rgba(0,0,0,.30);transform:translateY(-1px)}
.row:focus-visible{outline:2px solid var(--blue);outline-offset:1px}
.row.err{border-left:2px solid var(--err)}
.row.warn{border-left:2px solid var(--warn)}
.row .sev{width:7px;height:7px;border-radius:50%;margin-top:6px;flex:0 0 7px}
.row.err .sev{background:var(--err);box-shadow:0 0 8px rgba(255,107,107,.8)}
.row.warn .sev{background:var(--warn);box-shadow:0 0 8px rgba(242,180,92,.7)}
.row .body{flex:1;min-width:0}
.row .line1{display:flex;align-items:center;gap:8px;margin-bottom:3px}
.row .code{font:600 10.5px var(--mono);color:var(--text-2);
  background:rgba(255,255,255,.055);padding:1px 5px;border-radius:3px}
.row.err .code{color:#ff9c9c;background:rgba(255,107,107,.10)}
.row.warn .code{color:#f3c47e;background:rgba(242,180,92,.10)}
.row .ln{margin-left:auto;font:500 10.5px var(--mono);color:var(--text-3)}
.row .msg{font-size:12.5px;line-height:1.6;color:var(--text);word-break:break-word}
.row .hint{margin-top:7px;font-size:11.5px;line-height:1.55;color:var(--text-2);
  display:flex;gap:6px;padding-top:7px;border-top:1px dashed var(--line)}
.row .hint b{color:#8ab6ff;font-weight:600;flex:0 0 auto}
.clean{display:flex;align-items:center;gap:12px;padding:15px 16px;border:1px solid var(--line);
  border-radius:9px;background:linear-gradient(180deg,rgba(74,222,128,.07),rgba(255,255,255,.01))}
.clean .ic{width:30px;height:30px;flex:0 0 30px;border-radius:50%;display:grid;place-items:center;
  background:rgba(74,222,128,.13);color:var(--ok);box-shadow:0 0 18px rgba(74,222,128,.18)}
.clean .ic svg{width:16px;height:16px;fill:none;stroke:currentColor;stroke-width:2.2;
  stroke-linecap:round;stroke-linejoin:round}
.clean .tx{display:flex;flex-direction:column;gap:2px}
.clean .tx b{font:600 13px var(--ui)}
.clean .tx span{font-size:11.5px;color:var(--text-3)}
.notes{margin-top:14px;border:1px solid var(--line);border-radius:8px;
  background:rgba(255,255,255,.02);overflow:hidden}
.notes .h{display:flex;align-items:center;gap:7px;padding:8px 12px;font:600 11.5px var(--ui);
  color:var(--text-2);border-bottom:1px solid var(--line)}
.notes .h svg{width:13px;height:13px;fill:none;stroke:currentColor;stroke-width:1.8}
.notes .item{padding:7px 12px;font-size:11.5px;color:var(--text-3);font-family:var(--mono);
  border-top:1px solid rgba(255,255,255,.03)}
.notes .item:first-of-type{border-top:0}
/* ── empty state ────────────────────────────────────────────────────── */
.empty{height:100%;display:flex;flex-direction:column;align-items:center;justify-content:center;
  gap:7px;text-align:center;padding:24px;color:var(--text-3)}
.empty .glyph{
  width:44px;height:44px;border-radius:12px;display:grid;place-items:center;margin-bottom:6px;
  border:1px solid var(--line-2);
  background:linear-gradient(160deg,rgba(90,130,255,.16),rgba(139,108,255,.06));
  box-shadow:0 8px 26px rgba(70,110,255,.16);
}
.empty .glyph svg{width:20px;height:20px;fill:none;stroke:#9db8e8;stroke-width:1.6;
  stroke-linecap:round;stroke-linejoin:round}
.empty h3{font:600 13px var(--ui);color:var(--text-2)}
.empty p{font-size:11.5px;line-height:1.75;max-width:280px}
.empty kbd{font:600 10px var(--mono);padding:1px 5px;border-radius:3px;
  border:1px solid var(--line-2);background:var(--bg-3);color:var(--text-2)}
.empty .hints{margin-top:10px;display:flex;flex-wrap:wrap;gap:6px;justify-content:center;max-width:320px}
.empty .hints span{font-size:10.5px;color:var(--text-3);border:1px solid var(--line);
  border-radius:20px;padding:2px 9px;background:rgba(255,255,255,.02)}
/* ── run view ───────────────────────────────────────────────────────── */
/* 运行进度：加载条从 0 走到 100，右侧计时；走完即加载完成 */
.runbar{display:none;flex-direction:column;gap:7px;flex:0 0 auto;
  padding:9px 11px;border:1px solid var(--line);border-radius:9px;
  background:linear-gradient(180deg,rgba(255,255,255,.03),rgba(255,255,255,.01))}
body.running .runbar{display:flex;animation:barIn .2s ease}
.runbar.leaving{opacity:0;transform:translateY(-3px);transition:opacity .24s ease,transform .24s ease}
@keyframes barIn{from{opacity:0;transform:translateY(-4px)}to{opacity:1;transform:none}}
.rb-row{display:flex;align-items:center;gap:10px}
.rb-label{font:600 10.5px var(--mono);letter-spacing:.5px;color:var(--text-3)}
.rb-track{position:relative;flex:1;height:5px;border-radius:4px;overflow:hidden;
  background:rgba(255,255,255,.07);box-shadow:inset 0 1px 2px rgba(0,0,0,.35)}
.rb-fill{position:absolute;left:0;top:0;bottom:0;width:0%;border-radius:4px;
  background:linear-gradient(90deg,#3f7dff,#8b6cff 52%,#22d3ee);
  box-shadow:0 0 14px rgba(110,150,255,.55);
  transition:width .16s cubic-bezier(.25,.8,.3,1)}
.rb-fill::after{content:"";position:absolute;inset:0;border-radius:4px;
  background:linear-gradient(90deg,transparent,rgba(255,255,255,.55),transparent);
  transform:translateX(-100%);animation:sheen 1.15s linear infinite}
@keyframes sheen{to{transform:translateX(100%)}}
.rb-time{font:600 10.5px var(--mono);color:var(--text-2);min-width:46px;text-align:right}
.stages{display:flex;align-items:center;gap:5px;font-size:10.5px;color:var(--text-3);flex-wrap:wrap}
.stages span{padding:1px 8px;border-radius:20px;border:1px solid transparent;
  transition:color .18s,border-color .18s,background .18s,box-shadow .18s;white-space:nowrap}
.stages span.on{color:#d5e4ff;border-color:rgba(90,140,255,.5);background:rgba(77,141,255,.14);
  box-shadow:0 0 12px rgba(77,141,255,.25)}
.stages span.done{color:#7ee0b0;border-color:rgba(80,220,150,.28);background:rgba(80,220,150,.08)}
.stages span.bad{color:#ff9c9c;border-color:rgba(255,107,107,.4);background:rgba(255,107,107,.12)}
.stages i{font-style:normal;color:#323a46}
/* 终端逐行淡入 + 完成时的高光扫过 */
#run-stdout .tl{display:block;animation:lineIn .26s ease both}
@keyframes lineIn{from{opacity:0;transform:translateY(3px)}to{opacity:1;transform:none}}
.run-box{position:relative}
.run-box::after{content:"";position:absolute;inset:0;pointer-events:none;opacity:0;
  background:linear-gradient(100deg,transparent 32%,rgba(150,195,255,.16),transparent 68%)}
.run-box.flash::after{animation:boxFlash .8s ease-out}
@keyframes boxFlash{0%{opacity:0;transform:translateX(-45%)}35%{opacity:1}100%{opacity:0;transform:translateX(45%)}}
/* 运行按钮转圈 */
.spin{width:12px;height:12px;border-radius:50%;border:1.6px solid rgba(255,255,255,.3);
  border-top-color:#fff;animation:spin .7s linear infinite;display:none}
.btn.busy .spin{display:block}
.btn.busy{opacity:.8;cursor:progress}
@keyframes spin{to{transform:rotate(360deg)}}
/* 视图切换与诊断列表的入场 */
#out,#runview,#irview,#asmview,#disview{animation:viewIn .22s ease}
@keyframes viewIn{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}
.diag-list .row{animation:rowIn .26s ease both}
.diag-list .row:nth-child(1){animation-delay:0ms}
.diag-list .row:nth-child(2){animation-delay:26ms}
.diag-list .row:nth-child(3){animation-delay:52ms}
.diag-list .row:nth-child(4){animation-delay:78ms}
.diag-list .row:nth-child(5){animation-delay:104ms}
.diag-list .row:nth-child(6){animation-delay:130ms}
.diag-list .row:nth-child(7){animation-delay:156ms}
.diag-list .row:nth-child(8){animation-delay:182ms}
@keyframes rowIn{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.stdin-box{display:flex;flex-direction:column;gap:6px;flex:0 0 auto}
.stdin-box .lbl{display:flex;align-items:center;justify-content:space-between;
  font:500 11px var(--ui);color:var(--text-3)}
#run-stdin{height:66px;min-height:44px;resize:vertical;background:rgba(0,0,0,.28);
  border:1px solid var(--line-2);border-radius:7px;padding:8px 10px;color:var(--text);
  -webkit-text-fill-color:var(--text);font:12px/1.6 var(--mono);outline:0}
#run-stdin::placeholder{color:#525c6a}
#run-stdin:focus{border-color:var(--blue);box-shadow:0 0 0 3px rgba(77,141,255,.14)}
#run-out{flex:1;min-height:0;overflow-y:auto}
.run-box{border:1px solid var(--line);border-radius:9px;overflow:hidden;
  background:rgba(0,0,0,.30);box-shadow:0 10px 30px rgba(0,0,0,.25)}
.rb-head{display:flex;align-items:center;gap:10px;padding:8px 12px;
  border-bottom:1px solid var(--line);background:rgba(255,255,255,.03);font-size:11.5px}
.rb-head .dots{display:flex;gap:5px;margin-right:2px}
.rb-head .dots i{width:8px;height:8px;border-radius:50%;background:#39424f}
.rb-head .dots i:nth-child(1){background:#ff5f57}
.rb-head .dots i:nth-child(2){background:#febc2e}
.rb-head .dots i:nth-child(3){background:#28c840}
.rb-head .st-ok{color:var(--ok);font-weight:600}
.rb-head .st-bad{color:var(--err);font-weight:600}
.rb-head .rt{margin-left:auto;color:var(--text-3);font-family:var(--mono);font-size:11px}
pre#run-stdout,pre#run-stderr{margin:0;padding:12px 13px;font:12.5px/1.65 var(--mono);
  white-space:pre-wrap;word-break:break-word;color:#cfd9e4}
pre#run-stderr{color:#ffb0b0;border-top:1px solid var(--line);background:rgba(255,107,107,.05)}
.term-cap{padding:6px 12px;font:600 10.5px var(--mono);letter-spacing:.4px;color:var(--text-3);
  background:rgba(255,255,255,.02);border-top:1px solid var(--line)}
/* ── status bar ─────────────────────────────────────────────────────── */
.statusbar{display:flex;align-items:center;padding:0 12px;
  background:linear-gradient(180deg,rgba(255,255,255,.03),rgba(255,255,255,.012)),rgba(11,14,19,.72);
  backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);
  border-top:1px solid var(--line);font-size:11px;color:var(--text-3)}
.statusbar > *{display:inline-flex;align-items:center;gap:6px}
.sdiv{width:1px;height:12px;background:var(--line-2);margin:0 11px}
.st i{width:7px;height:7px;border-radius:50%;background:#5a6472;transition:background .2s}
.st.busy i{background:var(--warn);animation:pulse 1s ease-in-out infinite}
.st.ok i{background:var(--ok);box-shadow:0 0 8px rgba(74,222,128,.7)}
.st.bad i{background:var(--err);box-shadow:0 0 8px rgba(255,107,107,.7)}
.st.warn i{background:var(--warn);box-shadow:0 0 8px rgba(242,180,92,.6)}
.statusbar .right{margin-left:auto;gap:11px}
.statusbar b{color:var(--text-2);font-weight:500}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
@media (max-width:900px){
  main{grid-template-columns:1fr;grid-template-rows:minmax(0,1fr) minmax(0,1fr)}
  .tag{display:none}
}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
/* ── 生成被阻断：把错误变成可跳转的清单，而不是一句死话 ── */
.blocked{height:100%;display:flex;flex-direction:column;align-items:center;justify-content:center;
  padding:40px 26px;text-align:center}
.blocked .bk-ic{width:38px;height:38px;border-radius:11px;display:grid;place-items:center;margin-bottom:14px;
  background:rgba(255,107,107,.1);border:1px solid rgba(255,107,107,.28);color:#ff9c9c}
.blocked .bk-ic svg{width:19px;height:19px;fill:none;stroke:currentColor;stroke-width:1.7;
  stroke-linecap:round;stroke-linejoin:round}
.blocked h3{font:600 14px var(--ui);color:var(--text);letter-spacing:-.01em}
.blocked .bk-sub{margin-top:7px;font-size:11.5px;line-height:1.7;color:var(--text-3);max-width:380px}
.blocked .bk-list{margin-top:18px;width:100%;max-width:520px;display:flex;flex-direction:column;
  gap:6px;text-align:left}
.blocked .bk-item{display:flex;gap:9px;align-items:baseline;padding:9px 12px;border-radius:9px;
  cursor:pointer;background:rgba(255,107,107,.05);border:1px solid rgba(255,107,107,.16);
  transition:background .16s,border-color .16s}
.blocked .bk-item:hover{background:rgba(255,107,107,.11);border-color:rgba(255,107,107,.34)}
.blocked .bk-item .bk-ln{font:600 10.5px var(--mono);color:#ff9c9c;flex:0 0 auto}
.blocked .bk-item .bk-code{font:600 10px var(--mono);padding:1px 5px;border-radius:3px;flex:0 0 auto;
  background:rgba(255,107,107,.14);color:#ffb3b3}
.blocked .bk-item .bk-msg{font-size:11.5px;color:var(--text-2);line-height:1.5}
.blocked .bk-raw{margin-top:16px;max-width:520px;font:11px/1.7 var(--mono);color:var(--text-3);
  word-break:break-word}
.blocked .bk-act{margin-top:20px;display:flex;gap:8px}
</style>
</head>
<body data-view="diag">

<div class="bg" aria-hidden="true">
  <div class="orb orb-1"></div>
  <div class="orb orb-2"></div>
  <div class="orb orb-3"></div>
  <div class="orb orb-4"></div>
  <div class="grid"></div>
  <div class="noise"></div>
  <div class="watermark">&lt;/&gt;</div>
</div>
<div class="cursor-light" id="clight" aria-hidden="true"></div>
<div class="cursor-core" id="ccore" aria-hidden="true"></div>

<header class="topbar">
  <div class="brand">
    <span class="logo">&lt;/&gt;</span>
    <b>csub</b>
    <span class="ver">v2.4.0</span>
    <span class="tag">C 子集编译器 · 教学版</span>
  </div>
  <div class="grow"></div>
  <div class="actions">
    <button class="btn ghost" id="btn-sample" title="载入含若干典型问题的示例">
      <svg viewBox="0 0 24 24"><path d="M13 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V9z"/><path d="M13 3v6h6"/></svg>
      示例
    </button>
    <button class="btn ghost" id="btn-clear" title="清空编辑器">
      <svg viewBox="0 0 24 24"><path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13"/></svg>
      清空
    </button>
    <span class="vdiv"></span>
    <button class="btn" id="btn-asm" title="查看生成的 x86-64 汇编">
      <svg viewBox="0 0 24 24"><path d="M4 7h6M4 12h9M4 17h6"/><circle cx="18" cy="7" r="1.8"/><circle cx="18" cy="17" r="1.8"/></svg>
      汇编
    </button>
    <button class="btn" id="btn-run" title="编译、链接并运行（可带 stdin）">
      <svg viewBox="0 0 24 24"><path d="M7 4.5l12 7.5-12 7.5z"/></svg>
      <span class="spin"></span><span class="bt">运行</span>
    </button>
    <button class="btn primary" id="btn-check" title="检查代码（Ctrl + Enter）">
      <svg viewBox="0 0 24 24"><path d="M20 6L9 17l-5-5"/></svg>
      检查 <kbd>Ctrl</kbd><kbd>↵</kbd>
    </button>
  </div>
</header>

<main>
  <section class="pane">
    <div class="pane-head">
      <div class="file"><span class="dot"></span>main.c</div>
      <div class="head-right">
        <span class="lang">C</span><span class="sep">·</span>
        <span id="meta-lines">0 行</span><span class="sep">·</span>
        <span id="meta-chars">0 字符</span>
      </div>
    </div>
    <div class="editor">
      <div class="cmhost">
        <div id="editor" aria-label="C 源代码"></div>
        <div class="cm-ph" id="cmPh">在此粘贴 C 代码<br><br>支持 #include / 宏 / 结构体 / 指针 / 递归<br><br>Ctrl + Enter 检查 · Ctrl + F 查找</div>
      </div>
    </div>
  </section>

  <section class="pane">
    <div class="tabs" role="tablist" aria-label="输出面板">
      <button class="tab on" data-view="diag" role="tab" aria-selected="true">
        诊断 <span class="cnt" id="tab-diag-cnt"></span>
      </button>
      <button class="tab" data-view="run" role="tab" aria-selected="false">运行</button>
      <span class="tabsep"></span>
      <button class="tab" data-view="ir" role="tab" aria-selected="false">三地址码</button>
      <span class="chev">›</span>
      <button class="tab" data-view="asm" role="tab" aria-selected="false">汇编</button>
      <span class="chev">›</span>
      <button class="tab" data-view="disasm" role="tab" aria-selected="false">机器码</button>
    </div>
    <div class="views">
      <div class="view" id="out">
        <div class="empty">
          <div class="glyph">
            <svg viewBox="0 0 24 24"><path d="M12 8v4M12 16h.01"/>
              <path d="M10.3 3.9L2 18a2 2 0 0 0 1.7 3h16.6a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/></svg>
          </div>
          <h3>等待检查</h3>
          <p>把代码贴进左侧，按 <kbd>Ctrl</kbd> + <kbd>Enter</kbd>。<br>每条诊断会给出位置、级别与修改建议。</p>
          <div class="hints">
            <span>类型混淆</span><span>未初始化</span><span>scanf 漏 &amp;</span>
            <span>越界</span><span>死循环</span><span>漏 return</span>
          </div>
        </div>
      </div>

      <div class="view" id="runview">
        <div class="runbar" id="runbar">
          <div class="rb-row">
            <span class="rb-label">RUN</span>
            <div class="rb-track"><div class="rb-fill" id="rb-fill"></div></div>
            <span class="rb-time" id="rb-time">0.0s</span>
          </div>
          <div class="stages" id="run-stages">
            <span>词法/语法</span><i>›</i><span>三地址码</span><i>›</i>
            <span>汇编</span><i>›</i><span>链接</span><i>›</i><span>执行</span>
          </div>
        </div>
        <div class="stdin-box">
          <label class="lbl" for="run-stdin">
            <span>标准输入 · stdin</span>
            <span>scanf 从这里读取</span>
          </label>
          <textarea id="run-stdin" spellcheck="false"
            placeholder="每行一个输入项，例如：&#10;3 5"></textarea>
        </div>
        <div id="run-out">
          <div class="empty" style="min-height:220px">
            <div class="glyph">
              <svg viewBox="0 0 24 24"><path d="M7 4.5l12 7.5-12 7.5z"/></svg>
            </div>
            <h3>尚未运行</h3>
            <p>点击右上角「运行」，csub 会生成真正的 x86-64 汇编，交给 gcc 汇编链接后执行。</p>
          </div>
        </div>
      </div>

      <div class="view" id="irview">
        <div class="pane-tool">
          <span class="chip">三地址码</span>
          <span class="seg" id="ir-seg">
            <button data-sec="before" class="on">优化前</button>
            <button data-sec="after">优化后</button>
          </span>
          <span class="muted" id="ir-stat"></span>
        </div>
        <div class="codebox" id="ir-box"></div>
      </div>

      <div class="view" id="asmview">
        <div class="pane-tool">
          <span class="chip">x86-64 · Intel 语法</span>
          <span class="muted" id="asm-stat"></span>
        </div>
        <div class="codebox" id="asm-box"></div>
      </div>

      <div class="view" id="disview">
        <div class="pane-tool">
          <span class="chip alt">objdump -d -Mintel</span>
          <span class="muted" id="dis-stat"></span>
        </div>
        <div class="codebox" id="dis-box"></div>
      </div>
    </div>
  </section>
</main>

<footer class="statusbar">
  <span class="st" id="f-state"><i></i><span>就绪</span></span>
  <span class="sdiv"></span>
  <span>39 条规则</span>
  <span class="sdiv"></span>
  <span>零误报验证 <b>42</b> 份真实代码</span>
  <span class="right">
    <span id="f-count">—</span>
    <span class="sdiv"></span>
    <span id="f-size">0 行</span>
  </span>
</footer>

<script src="/cm/codemirror.min.js"></script>
<script src="/cm/clike.min.js"></script>
<script src="/cm/closebrackets.min.js"></script>
<script src="/cm/matchbrackets.min.js"></script>
<script src="/cm/active-line.min.js"></script>
<script src="/cm/searchcursor.min.js"></script>
<script src="/cm/search.min.js"></script>
<script src="/cm/dialog.min.js"></script>
<script>
'use strict';
const $ = id => document.getElementById(id);
if(location.hash==='#t'){setTimeout(()=>{$('btn-sample').click();},300)}
const out = $('out');

/* 真编辑器（CodeMirror）：任意位置点一下就能改，选区/撤销/查找都是原生的 */
const cm = CodeMirror($('editor'), {
  value: '',
  mode: 'text/x-csrc',
  theme: 'csub',
  lineNumbers: true,
  lineWrapping: false,
  indentUnit: 4,
  tabSize: 4,
  indentWithTabs: false,
  smartIndent: true,
  autoCloseBrackets: true,
  matchBrackets: true,
  styleActiveLine: true,
  gutters: ['CodeMirror-linenumbers', 'marks'],
  extraKeys: {
    'Ctrl-Enter': () => runCheck(),
    'Cmd-Enter': () => runCheck(),
    'Tab': c => { if (c.somethingSelected()) c.indentSelection('add');
                  else c.replaceSelection('    ', 'end'); },
    'Ctrl-F': 'findPersistent',
    'Cmd-F': 'findPersistent',
    'Shift-Ctrl-F': 'replace',
    'Ctrl-G': 'findNext',
    'Shift-Ctrl-G': 'findPrev'
  }
});
/* 兼容层：页面前面写的是 textarea 的老接口，这里换成 CodeMirror 的实现 */
const code = {
  get value() { return cm.getValue(); },
  set value(v) { cm.setValue(v); },
  get selectionStart() { return cm.indexFromPos(cm.getCursor()); },
  setSelectionRange(a, b) { cm.setSelection(cm.posFromIndex(a), cm.posFromIndex(b)); },
  get scrollTop() { return cm.getScrollInfo().top; },
  set scrollTop(v) { const i = cm.getScrollInfo(); cm.scrollTo(i.left, v); },
  get clientHeight() { return cm.getScrollInfo().clientHeight; },
  focus() { cm.focus(); }
};
const ICON = {
  check: '<svg viewBox="0 0 24 24"><path d="M20 6L9 17l-5-5"/></svg>',
  info: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 16v-4.5M12 8h.01"/></svg>'
};

/* 鼠标聚光：主光斑 + 内核光点跟随指针，网格微位移做视差 */
(function(){
  const cl = $('clight'), cc = $('ccore');
  let mx = 0, my = 0, raf = 0, seen = false;
  const root = document.documentElement;
  function frame(){
    raf = 0;
    const t = `translate3d(${mx}px,${my}px,0)`;
    cl.style.transform = t; cc.style.transform = t;
    root.style.setProperty('--mx', mx + 'px');
    root.style.setProperty('--my', my + 'px');
  }
  addEventListener('pointermove', e => {
    mx = e.clientX; my = e.clientY;
    if (!seen){ seen = true; document.body.classList.add('has-cursor'); }
    if (!raf) raf = requestAnimationFrame(frame);
  }, {passive: true});
  addEventListener('pointerdown', e => {           // 按下时内核闪一下
    cc.style.animation = 'none'; void cc.offsetWidth;
    cc.style.animation = 'corePulse .45s ease-out';
  }, {passive: true});
  document.documentElement.addEventListener('mouseleave', () => {
    document.body.classList.remove('has-cursor'); seen = false;
  });
  /* 诊断卡片内的高光跟指针 */
  document.addEventListener('pointermove', e => {
    const row = e.target.closest && e.target.closest('.row');
    if (!row) return;
    const r = row.getBoundingClientRect();
    row.style.setProperty('--rx', (e.clientX - r.left) + 'px');
    row.style.setProperty('--ry', (e.clientY - r.top) + 'px');
  }, {passive: true});
})();

const SAMPLE = `#include <stdio.h>
#include <stdlib.h>

/* 这段代码埋了 4 个典型问题 */

int main() {
    int  a[5];
    int  i, sum = 0;

    /* ① 循环越界 */
    for (i = 0; i <= 5; i++) {
        a[i] = i * 2;
    }

    /* ② 赋值当比较 */
    if (sum = 10) {
        printf("%d\\n", sum);
    }

    /* ③ scanf 漏写 & */
    int n;
    scanf("%d", n);

    /* ④ 未声明变量 */
    printf("%d\\n", undeclared);

    return 0;
}
`;

let errLines = new Set(), warnLines = new Set();
let dirty = true;            // 代码改动后，派生视图需要重新生成

/* ═══ 语法高亮 ═══ */
const KW = new Set(['if','else','while','for','return','break','continue',
  'switch','case','default','do','goto','sizeof','struct','union','enum',
  'typedef','static','const','extern','inline','volatile','restrict',
  'signed','unsigned','_Bool','bool','true','false','NULL']);
const TY = new Set(['int','char','void','float','double','long','short',
  'size_t','FILE']);

function esc(s) {
  return String(s).replace(/[&<>"]/g, c => (
    {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
}

function hlLine(line) {
  let out = '', i = 0, n = line.length;
  while (i < n) {
    const ch = line[i];
    if (ch === '/' && line[i+1] === '/') {
      out += `<span class="c">${esc(line.slice(i))}</span>`; break;
    }
    if (ch === '/' && line[i+1] === '*') {
      const e = line.indexOf('*/', i + 2);
      if (e >= 0) {
        out += `<span class="c">${esc(line.slice(i, e + 2))}</span>`;
        i = e + 2; continue;
      }
      out += `<span class="c">${esc(line.slice(i))}</span>`; break;
    }
    if (ch === '"' || ch === "'") {
      const q = ch; let j = i + 1;
      while (j < n) {
        if (line[j] === '\\') { j += 2; continue; }
        if (line[j] === q) { j++; break; }
        j++;
      }
      out += `<span class="s">${esc(line.slice(i, j))}</span>`;
      i = j; continue;
    }
    if (ch === '#' && line.slice(0, i).trim() === '') {
      out += `<span class="p">${esc(line.slice(i))}</span>`; break;
    }
    if (/[A-Za-z_]/.test(ch)) {
      let j = i;
      while (j < n && /[A-Za-z0-9_]/.test(line[j])) j++;
      const w = line.slice(i, j);
      const cls = KW.has(w) ? 'k' : (TY.has(w) ? 't' : null);
      if (cls) out += `<span class="${cls}">${esc(w)}</span>`;
      else if (line[j] === '(') out += `<span class="f">${esc(w)}</span>`;
      else out += esc(w);
      i = j; continue;
    }
    if (/[0-9]/.test(ch)) {
      let j = i;
      while (j < n && /[0-9a-fA-FxX.]/.test(line[j])) j++;
      out += `<span class="n">${esc(line.slice(i, j))}</span>`;
      i = j; continue;
    }
    out += esc(ch); i++;
  }
  return out;
}

/* 高亮由 CodeMirror 自己做，这里只留空实现给老调用点 */
function renderHighlight() {}

/* ═══ 汇编高亮 ═══ */
const REG = /\b(rax|rbx|rcx|rdx|rsi|rdi|rbp|rsp|rip|r8|r9|r10|r11|r12|r13|r14|r15|eax|ebx|ecx|edx|esi|edi|ebp|esp|ax|bx|cx|dx|al|bl|cl|dl|xmm\d+)\b/g;
const PTRW = /\b(PTR|BYTE|WORD|DWORD|QWORD)\b/g;
const NUM = /\b(0x[0-9a-fA-F]+|-?\d+)\b/g;

function hlAsm(line) {
  if (/^\s*#/.test(line) || /^\s*$/.test(line)) {
    return `<span class="a-c">${esc(line)}</span>`;
  }
  if (/^\s*\./.test(line)) return `<span class="a-d">${esc(line)}</span>`;
  const lab = line.match(/^(\s*)([A-Za-z_.$][\w.$]*:)(.*)$/);
  if (lab) return lab[1] + `<span class="a-l">${esc(lab[2])}</span>` + asmOps(lab[3]);
  return asmOps(line);
}
function asmOps(s) {
  const m = s.match(/^(\s*)([a-z][a-z0-9.]*)([\s\S]*)$/i);
  let head = '', rest = s;
  if (m) { head = m[1] + `<span class="a-m">${esc(m[2])}</span>`; rest = m[3]; }
  return head + esc(rest)
    .replace(PTRW, '<span class="a-p">$1</span>')
    .replace(/(_str_\d+|\.L[\w.]+)/g, '<span class="a-s">$1</span>')
    .replace(NUM, '<span class="a-n">$1</span>')
    .replace(REG, '<span class="a-r">$1</span>');
}
function numbered(lines, hler) {
  return lines.map((l, i) =>
    `<div class="ln"><span class="no">${i + 1}</span><span class="tx">${hler(l)}</span></div>`
  ).join('');
}

/* ═══ 行号 / 错误点 ═══ */
function paintMarks() {
  cm.clearGutter('marks');
  const total = cm.lineCount();
  const dot = kind => { const d = document.createElement('div'); d.className = 'gm ' + kind; return d; };
  for (const ln of warnLines)
    if (ln >= 1 && ln <= total && !errLines.has(ln)) cm.setGutterMarker(ln - 1, 'marks', dot('warn'));
  for (const ln of errLines)
    if (ln >= 1 && ln <= total) cm.setGutterMarker(ln - 1, 'marks', dot('err'));
}
function renderGutter() { paintMarks(); }

let curLine = 0;
function updateCaret() {}

function refreshMeta() {
  const v = code.value;
  const lines = v ? v.split('\n').length : 0;
  $('meta-lines').textContent = lines + ' 行';
  $('meta-chars').textContent = v.length + ' 字符';
  $('f-size').textContent = lines + ' 行';
}

function setState(cls, text) {
  const el = $('f-state');
  el.className = 'st ' + cls;
  el.lastElementChild.textContent = text;
}

/* ═══ 视图切换 ═══ */
const LOADERS = {ir: loadIr, asm: loadAsm, disasm: loadDisasm};
function setView(v) {
  document.body.dataset.view = v;
  document.querySelectorAll('.tab').forEach(t => {
    const on = t.dataset.view === v;
    t.classList.toggle('on', on);
    t.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  if (LOADERS[v]) LOADERS[v]();
}
document.querySelectorAll('.tab').forEach(t => {
  t.onclick = () => setView(t.dataset.view);
});

/* ═══ 事件 ═══ */
function markDirty() {
  dirty = true;
  $('ir-stat').textContent = '';
  $('asm-stat').textContent = '';
  $('dis-stat').textContent = '';
}
cm.on('change', () => {
  errLines.clear(); warnLines.clear();
  markDirty(); paintMarks(); refreshMeta();
  $('cmPh').classList.toggle('off', cm.getValue() !== '');
});
cm.on('cursorActivity', () => { curLine = cm.getCursor().line + 1; });

/* ═══ 请求 ═══ */
async function post(path, body) {
  const r = await fetch(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body)
  });
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}

async function runCheck() {
  const src = code.value;
  setView('diag');
  if (!src.trim()) {
    out.innerHTML = `<div class="empty">
      <div class="glyph">${ICON.info}</div>
      <h3>代码是空的</h3><p>先粘贴一些 C 代码</p></div>`;
    setState('', '就绪');
    return;
  }
  setState('busy', '检查中…');
  try {
    render(await post('/api/check', {code: src}));
  } catch (e) {
    out.innerHTML = `<div class="clean" style="border-color:#5b2a2a">
      <span class="ic" style="background:rgba(255,107,107,.12);color:#ff9c9c">${ICON.info}</span>
      <div class="tx"><b>请求失败</b><span>${esc(e.message)}</span></div></div>`;
    setState('bad', '请求失败');
  }
}

/* ═══ 渲染诊断 ═══ */
function render(data) {
  const ds = data.diags || [];
  const nE = ds.filter(d => d.level === 'error').length;
  const nW = ds.filter(d => d.level === 'warning').length;

  errLines.clear(); warnLines.clear();
  for (const d of ds) {
    if (d.line > 0) {
      if (d.level === 'error') errLines.add(d.line);
      else warnLines.add(d.line);
    }
  }
  curLine = 0;
  renderGutter(); updateCaret();

  let html = '';
  if (!ds.length) {
    html += `<div class="clean">
      <span class="ic">${ICON.check}</span>
      <div class="tx"><b>没有发现问题</b><span>已通过 39 条规则检查</span></div>
    </div>`;
  } else {
    html += `<div class="diag-sum">
      ${nE ? `<span class="pill err">${nE} 个错误</span>` : ''}
      ${nW ? `<span class="pill warn">${nW} 个警告</span>` : ''}
      <span>共 ${ds.length} 条 · 点击可跳到对应行</span>
    </div><div class="diag-list">`;
    for (const d of ds) {
      const lv = d.level === 'error' ? 'err' : 'warn';
      html += `<article class="row ${lv}" data-line="${d.line}" tabindex="0" role="button">
        <span class="sev"></span>
        <div class="body">
          <div class="line1">
            <span class="code">${esc(d.code)}</span>
            <span class="ln">${d.line > 0 ? '第 ' + d.line + ' 行' : ''}</span>
          </div>
          <div class="msg">${esc(d.msg)}</div>
          ${d.hint ? `<div class="hint"><b>建议</b><span>${esc(d.hint)}</span></div>` : ''}
        </div>
      </article>`;
    }
    html += `</div>`;
  }

  if (data.notes && data.notes.length) {
    html += `<div class="notes"><div class="h">${ICON.info} 预处理说明</div>`;
    for (const n of data.notes) html += `<div class="item">${esc(n)}</div>`;
    html += `</div>`;
  }

  out.innerHTML = html;

  out.querySelectorAll('.row').forEach(el => {
    const go = () => jumpTo(parseInt(el.dataset.line, 10));
    el.onclick = go;
    el.onkeydown = e => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); }
    };
  });

  const cnt = $('tab-diag-cnt');
  cnt.textContent = ds.length || '';
  cnt.className = 'cnt' + (nE ? ' err' : '');
  $('f-count').textContent = ds.length ? `${nE} 错误 · ${nW} 警告` : '0 条';
  setState(nE ? 'bad' : (ds.length ? 'warn' : 'ok'),
           ds.length ? `${ds.length} 条诊断` : '通过');
}

function jumpTo(line) {
  if (!line || line < 1) return;
  const n = Math.min(line, cm.lineCount());
  cm.focus();
  cm.setSelection({line: n - 1, ch: 0}, {line: n - 1, ch: cm.getLine(n - 1).length});
  cm.scrollIntoView({line: n - 1, ch: 0}, 120);
}

/* ═══ 三地址码 ═══ */
let irSections = {before: '', after: ''};
let irSection = 'before';

function splitIr(text) {
  const lines = String(text || '').split('\n');
  const res = {before: [], after: []};
  let cur = null, stat = '';
  for (const ln of lines) {
    if (/^;\s*-+\s*优化前/.test(ln)) { cur = res.before; continue; }
    if (/^;\s*-+\s*优化后/.test(ln)) { cur = res.after; continue; }
    if (/^;\s*指令数/.test(ln)) { stat = ln.replace(/^;\s*/, '').trim(); continue; }
    if (cur) cur.push(ln);
  }
  return {before: res.before.join('\n').replace(/\s+$/, ''),
          after: res.after.join('\n').replace(/\s+$/, ''), stat: stat};
}

function showIrSection(sec) {
  irSection = sec;
  document.querySelectorAll('#ir-seg button').forEach(b =>
    b.classList.toggle('on', b.dataset.sec === sec));
  const txt = irSections[sec];
  $('ir-box').innerHTML = txt
    ? numbered(txt.split('\n'), hlIr)
    : '<div class="empty" style="height:auto;padding:40px"><h3>没有内容</h3></div>';
}
$('ir-seg').addEventListener('click', e => {
  const b = e.target.closest('button');
  if (b) showIrSection(b.dataset.sec);
});

function hlIr(line) {
  const s = esc(line);
  if (/^\s*;/.test(line)) return `<span class="a-c">${s}</span>`;
  const lab = line.match(/^(\s*)([A-Za-z_]\w*:)\s*$/);
  if (lab) return lab[1] + `<span class="a-l">${esc(lab[2])}</span>`;
  return s
    .replace(/\b(func\s+\w+|L\d+|end\s+func\s+\w+)\b/g, '<span class="a-l">$1</span>')
    .replace(/\b(return|call|goto|ifFalse|ifTrue|if)\b/g, '<span class="a-m">$1</span>')
    .replace(/\b(t\d+)\b/g, '<span class="a-r">$1</span>')
    .replace(/\b(-?\d+)\b/g, '<span class="a-n">$1</span>')
    .replace(/("[^"]*")/g, '<span class="a-s">$1</span>');
}

async function loadIr(force) {
  if (!code.value.trim()) {
    irSections = {before: '（没有代码）', after: ''};
    showIrSection('before');
    return;
  }
  if (!dirty && !force && irSections.before) {
    showIrSection(irSection); return;
  }
  $('ir-box').innerHTML = '<div class="empty" style="height:auto;padding:40px"><h3>生成中…</h3></div>';
  try {
    const d = await post('/api/ir', {code: code.value});
    const sp = splitIr(d.ir || '');
    irSections = {before: sp.before, after: sp.after || sp.before};
    $('ir-stat').textContent = sp.stat || '';
    showIrSection('before');
    setState('ok', 'IR 已生成');
  } catch (e) {
    $('ir-box').textContent = '生成失败：' + e.message;
    setState('bad', 'IR 生成失败');
  }
}

/* ═══ 生成被阻断 ═══ */
/* 语义检查没过时后端只回一句 error。光把这句话贴出来，人只会以为功能坏了——
   所以这里再查一次诊断，把真正卡住的错误列成可点击的清单。 */
async function showBlocked(box, kind, err) {
  let errs = [];
  try {
    const d = await post('/api/check', {code: code.value});
    errs = (d.diags || []).filter(x => x.level === 'error');
  } catch (_) {}
  const ic = `<span class="bk-ic">${ICON.info}</span>`;
  if (!errs.length) {
    box.innerHTML = `<div class="blocked">${ic}<h3>暂时生成不了${kind}</h3>
      <p class="bk-sub">编译器没能走完这一步，下面是它给出的原因。</p>
      <div class="bk-raw">${esc(err || '未知错误')}</div></div>`;
    return;
  }
  let list = '';
  for (const d of errs.slice(0, 8)) {
    list += `<div class="bk-item" data-line="${d.line}" role="button" tabindex="0">
      <span class="bk-ln">${d.line > 0 ? '第 ' + d.line + ' 行' : '—'}</span>
      <span class="bk-code">${esc(d.code)}</span>
      <span class="bk-msg">${esc(d.msg)}</span></div>`;
  }
  if (errs.length > 8) list += `<div class="bk-raw">还有 ${errs.length - 8} 处错误…</div>`;
  box.innerHTML = `<div class="blocked">${ic}
    <h3>暂时生成不了${kind}</h3>
    <p class="bk-sub">代码里还有 ${errs.length} 处错误。语义检查通过之后，编译器才会往下生成${kind}。</p>
    <div class="bk-list">${list}</div>
    <div class="bk-act"><button class="btn" data-act="diag">打开诊断面板</button></div></div>`;
  box.querySelectorAll('.bk-item').forEach(el => el.addEventListener('click', () => {
    const ln = +el.dataset.line;
    if (ln > 0) jumpTo(ln);
  }));
  const b = box.querySelector('[data-act="diag"]');
  if (b) b.addEventListener('click', () => { setView('diag'); runCheck(); });
}

/* ═══ 汇编 ═══ */
async function loadAsm(force) {
  if (!code.value.trim()) {
    $('asm-box').innerHTML = '<div class="empty" style="height:auto;padding:40px"><h3>没有代码</h3></div>';
    return;
  }
  if (!dirty && !force && $('asm-box').dataset.loaded === '1') return;
  $('asm-box').innerHTML = '<div class="empty" style="height:auto;padding:40px"><h3>生成中…</h3></div>';
  try {
    const r = await post('/api/asm', {code: code.value});
    if (!r.ok) {
      $('asm-box').dataset.loaded = '';
      await showBlocked($('asm-box'), '汇编', r.error);
      setState('bad', '汇编生成失败');
      return;
    }
    const lines = r.asm.split('\n');
    $('asm-box').innerHTML = numbered(lines, hlAsm);
    $('asm-box').dataset.loaded = '1';
    const inst = lines.filter(l => /^\s+[a-z]/.test(l) && !/^\s*\./.test(l)).length;
    $('asm-stat').textContent = `${lines.length} 行 · ${inst} 条指令 · 函数 ${r.funcs.join(', ')}`;
    setState('ok', '汇编已生成');
  } catch (e) {
    $('asm-box').textContent = '生成失败：' + e.message;
    setState('bad', '汇编生成失败');
  }
}

/* ═══ 机器码 ═══ */
function hlDis(line) {
  const m = line.match(/^(\s*)([0-9a-f]+):\s+((?:[0-9a-f]{2}\s)+)\s*(.*)$/i);
  if (m) {
    return `<span class="ds-addr">${m[1]}${esc(m[2])}</span>:  ` +
      `<span class="ds-bytes">${esc(m[3].trimEnd())}</span>  ` +
      asmOps(m[4]);
  }
  const sym = line.match(/^([0-9a-f]+)\s+<(.*)>:$/i);
  if (sym) return `<span class="a-l">${esc(line)}</span>`;
  return `<span class="a-c">${esc(line)}</span>`;
}

async function loadDisasm(force) {
  if (!code.value.trim()) {
    $('dis-box').innerHTML = '<div class="empty" style="height:auto;padding:40px"><h3>没有代码</h3></div>';
    return;
  }
  if (!dirty && !force && $('dis-box').dataset.loaded === '1') return;
  $('dis-box').innerHTML = '<div class="empty" style="height:auto;padding:40px"><h3>反汇编中…</h3></div>';
  try {
    const r = await post('/api/disasm', {code: code.value});
    if (!r.ok) {
      $('dis-box').dataset.loaded = '';
      await showBlocked($('dis-box'), '反汇编', r.error);
      setState('bad', '反汇编失败');
      return;
    }
    const lines = r.text.split('\n');
    $('dis-box').innerHTML = lines.map(l =>
      `<div class="ln"><span class="tx">${hlDis(l)}</span></div>`).join('');
    $('dis-box').dataset.loaded = '1';
    const inst = lines.filter(l => /^\s*[0-9a-f]+:\s/.test(l)).length;
    $('dis-stat').textContent = `${inst} 条机器指令`;
    setState('ok', '反汇编完成');
  } catch (e) {
    $('dis-box').textContent = '失败：' + e.message;
    setState('bad', '反汇编失败');
  }
}

/* ═══ 编译运行 ═══ */
const STAGE_AT = [0, 240, 560, 880, 1180];   // 各阶段预计开始时刻(ms)
let rbTimer = 0, rbStart = 0, rbCur = -1;

function rbStages() {
  return [...$('run-stages').children].filter(n => n.tagName === 'SPAN');
}

function rbStartBar() {
  const fill = $('rb-fill'), tm = $('rb-time'), bar = $('runbar');
  bar.classList.remove('leaving');
  document.body.classList.add('running');
  rbStart = performance.now(); rbCur = -1;
  fill.style.width = '0%'; tm.textContent = '0.0s';
  rbStages().forEach(s => s.className = '');
  clearInterval(rbTimer);
  rbTimer = setInterval(() => {
    const dt = performance.now() - rbStart;
    // 没有真实进度回调，用时间曲线逼近：越接近完成走得越慢，最多到 92%
    const target = dt < 300 ? 20 : dt < 700 ? 46 : dt < 1200 ? 70 : dt < 1900 ? 86 : 92;
    const now = parseFloat(fill.style.width) || 0;
    fill.style.width = Math.min(target, now + Math.max(.4, (target - now) * .16)).toFixed(1) + '%';
    tm.textContent = (dt / 1000).toFixed(1) + 's';
    let k = 0;
    while (k + 1 < STAGE_AT.length && dt >= STAGE_AT[k + 1]) k++;
    if (k !== rbCur) {
      const st = rbStages();
      if (rbCur >= 0 && st[rbCur]) st[rbCur].className = 'done';
      if (st[k]) st[k].className = 'on';
      rbCur = k;
    }
  }, 16);
}

function rbEndBar(ok, failAt) {
  clearInterval(rbTimer);
  const fill = $('rb-fill'), tm = $('rb-time'), bar = $('runbar');
  const dt = performance.now() - rbStart;
  fill.style.width = '100%';
  tm.textContent = (dt / 1000).toFixed(2) + 's';
  rbStages().forEach((s, i) => {
    if (!ok) s.className = i === (failAt >= 0 ? failAt : Math.max(rbCur, 0)) ? 'bad'
                         : (i < (failAt >= 0 ? failAt : rbCur) ? 'done' : '');
    else s.className = 'done';
  });
  setTimeout(() => {
    bar.classList.add('leaving');
    setTimeout(() => { document.body.classList.remove('running'); bar.classList.remove('leaving'); }, 240);
  }, 420);
}

/* 输出逐行淡入（行数多就不逐行动画，免得卡） */
function termHtml(txt) {
  const lines = String(txt).split('\n');
  const anim = lines.length <= 60 ? lines.length : 0;
  return lines.map((l, i) => i < anim
    ? `<span class="tl" style="animation-delay:${i * 16}ms">${esc(l) || ' '}</span>`
    : esc(l)).join('\n');
}

async function runProgram() {
  const src = code.value;
  if (!src.trim()) { setState('', '代码是空的'); return; }
  setView('run');
  const btn = $('btn-run');
  if (btn.classList.contains('busy')) return;
  btn.classList.add('busy'); btn.querySelector('.bt').textContent = '运行中';

  const outBox = $('run-out');
  outBox.innerHTML = `<div class="empty" style="min-height:200px">
    <div class="glyph">${ICON.info}</div>
    <h3>编译运行中…</h3><p>csub → x86-64 汇编 → gcc 汇编链接 → 执行</p></div>`;
  setState('busy', '编译运行中…');
  rbStartBar();
  const t0 = performance.now();
  try {
    const r = await post('/api/run', {code: src, stdin: $('run-stdin').value});
    const ms = Math.round(performance.now() - t0);
    if (r.diags && r.diags.length) {
      errLines.clear(); warnLines.clear();
      for (const d of r.diags) {
        if (d.line > 0) (d.level === 'error' ? errLines : warnLines).add(d.line);
      }
      curLine = 0; renderGutter(); updateCaret();
    }
    const failAt = {semantic: 0, codegen: 1, build: 3, run: 4}[r.stage];
    rbEndBar(!!r.ok, failAt === undefined ? -1 : failAt);
    const stageTxt = {semantic: '语义检查未通过', codegen: '代码生成失败',
                      build: '汇编 / 链接失败', run: '运行完成'}[r.stage] || r.stage;
    let html = `<div class="run-box">
      <div class="rb-head">
        <span class="dots"><i></i><i></i><i></i></span>
        <span class="${r.ok ? 'st-ok' : 'st-bad'}">${r.ok ? '● ' : '✕ '}${stageTxt}</span>
        <span class="rt">${r.exit !== null && r.exit !== undefined
          ? 'exit ' + r.exit + ' · ' : ''}${ms} ms</span>
      </div>
      <pre id="run-stdout">${termHtml(r.stdout || '（无输出）')}</pre>` +
      (r.stderr
        ? `<div class="term-cap">STDERR</div><pre id="run-stderr">${termHtml(r.stderr)}</pre>`
        : '') +
      `</div>`;
    outBox.innerHTML = html;
    const box = outBox.querySelector('.run-box');
    if (box) { box.classList.add('flash'); setTimeout(() => box.classList.remove('flash'), 900); }
    setState(r.ok ? 'ok' : 'bad', r.ok ? '运行完成' : stageTxt);
  } catch (e) {
    rbEndBar(false, -1);
    outBox.innerHTML = `<div class="run-box">
      <div class="rb-head"><span class="dots"><i></i><i></i><i></i></span>
        <span class="st-bad">✕ 请求失败</span></div>
      <pre id="run-stderr">${esc(e.message)}</pre></div>`;
    setState('bad', '请求失败');
  } finally {
    btn.classList.remove('busy'); btn.querySelector('.bt').textContent = '运行';
  }
}

/* ═══ 按钮 ═══ */
$('btn-check').onclick = runCheck;
$('btn-asm').onclick = () => setView('asm');
$('btn-run').onclick = runProgram;
$('btn-sample').onclick = () => {
  code.value = SAMPLE;
  errLines.clear(); warnLines.clear(); markDirty();
  curLine = 0; renderGutter(); refreshMeta(); renderHighlight(); updateCaret();
  runCheck();
};
$('btn-clear').onclick = () => {
  code.value = '';
  errLines.clear(); warnLines.clear(); markDirty();
  curLine = 0; renderGutter(); refreshMeta(); renderHighlight(); updateCaret();
  setView('diag');
  out.innerHTML = `<div class="empty">
    <div class="glyph">${ICON.info}</div>
    <h3>等待检查</h3>
    <p>把代码贴进左侧，按 <kbd>Ctrl</kbd> + <kbd>Enter</kbd>。</p></div>`;
  $('tab-diag-cnt').textContent = '';
  $('f-count').textContent = '—';
  setState('', '就绪');
  code.focus();
};

document.addEventListener('keydown', e => {
  if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
    e.preventDefault();
    $('btn-check').click();
  }
});

renderGutter(); refreshMeta(); renderHighlight(); updateCaret(); code.focus();
</script>
</body>
</html>
'''


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # 只在出错时打印，避免每次请求刷屏
        pass

    def _send(self, code, body, ctype):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif self.path.startswith("/cm/"):
            # 编辑器静态资源，只认 cm/ 目录下的单层文件名
            name = self.path[4:].split("?")[0]
            if name != os.path.basename(name):
                self._send(404, "not found", "text/plain; charset=utf-8")
                return
            try:
                with open(os.path.join(CM_DIR, name), "rb") as f:
                    body = f.read()
            except OSError:
                self._send(404, "not found", "text/plain; charset=utf-8")
                return
            ctype = ("text/css; charset=utf-8" if name.endswith(".css")
                     else "application/javascript; charset=utf-8")
            self._send(200, body, ctype)
        elif self.path == "/api/ping":
            self._send(200, json.dumps({"ok": True}),
                       "application/json; charset=utf-8")
        else:
            self._send(404, "not found", "text/plain; charset=utf-8")

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_SRC + 4096:
                # 必须把请求体读掉再回响应，否则客户端收到
                # "连接被中止"（WinError 10053）而不是 413。
                try:
                    self.rfile.read(min(n, 1 << 20))
                except Exception:
                    pass
                self._send(413, json.dumps(
                    {"ok": False, "stage": "io",
                     "diags": [{"level": "error", "code": "E0",
                                "line": 0, "col": 0,
                                "msg": "代码超过 200KB，请精简后再试",
                                "hint": ""}],
                     "notes": []}, ensure_ascii=False),
                    "application/json; charset=utf-8")
                return
            payload = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            src = payload.get("code") or ""

            if self.path == "/api/check":
                result = check_text(src)
            elif self.path == "/api/ir":
                result = {"ir": get_ir(src)}
            elif self.path == "/api/asm":
                result = get_asm(src)
            elif self.path == "/api/disasm":
                result = get_disasm(src)
            elif self.path == "/api/run":
                stdin_data = payload.get("stdin") or ""
                result = run_code(src, stdin_data)
            else:
                self._send(404, json.dumps({"ok": False}),
                           "application/json; charset=utf-8")
                return

            self._send(200, json.dumps(result, ensure_ascii=False),
                       "application/json; charset=utf-8")
        except Exception:
            # 工具本身崩了也要让页面看到，不能白屏
            tb = traceback.format_exc()[-800:]
            self._send(500, json.dumps(
                {"ok": False, "stage": "crash",
                 "diags": [{"level": "error", "code": "E99", "line": 0,
                            "col": 0,
                            "msg": "工具内部错误（这是 csub 的 bug）",
                            "hint": tb}],
                 "notes": []}, ensure_ascii=False),
                "application/json; charset=utf-8")


def main():
    ap = argparse.ArgumentParser(description="csub 网页版")
    ap.add_argument("--port", type=int, default=8777)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--open", action="store_true", help="启动后打开浏览器")
    args = ap.parse_args()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    url = "http://%s:%d" % (args.host, args.port)
    print("csub web 已启动: " + url)
    print("按 Ctrl+C 停止")
    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
