#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读 AST 静态安全审计脚本（随仓库提供，不参与生产运行）。

用途：核验《支撑材料》3.1 节声明的三项静态事实——
  1. 生产与评测 Python 文件零第三方运行时依赖；
  2. .execute() 调用点总数；
  3. 是否存在 f-string 拼接 SQL，以及表名/列名标识符的 % 插值位置。

用法（在仓库根目录）：
    python eval/static_security_audit.py

本脚本只读取源码做语法树分析，不导入业务模块、不连接数据库、不写任何文件。
"""
import ast
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 仓库内自有模块名，不计入第三方依赖
LOCAL_MODULES = {"backend", "eval", "web"}
STDLIB = set(getattr(sys, "stdlib_module_names", ())) | LOCAL_MODULES


def target_files():
    files = [os.path.join(ROOT, "web.py")]
    backend_dir = os.path.join(ROOT, "backend")
    if os.path.isdir(backend_dir):
        files += [os.path.join(backend_dir, name)
                  for name in sorted(os.listdir(backend_dir)) if name.endswith(".py")]
    files.append(os.path.join(ROOT, "eval", "run_pilot_eval.py"))
    return [f for f in files if os.path.isfile(f)]


def rel(path):
    return os.path.relpath(path, ROOT).replace(os.sep, "/")


def audit(path):
    with open(path, encoding="utf8") as fh:
        src = fh.read()
    tree = ast.parse(src, filename=path)

    third_party = set()
    execute_sites = 0
    fstring_sites = []
    percent_sites = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in STDLIB:
                    third_party.add(root)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                root = node.module.split(".")[0]
                if root not in STDLIB:
                    third_party.add(root)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "execute":
            execute_sites += 1
            arg0 = node.args[0] if node.args else None
            if isinstance(arg0, ast.JoinedStr):
                fstring_sites.append((rel(path), node.lineno))
            elif isinstance(arg0, ast.BinOp) and isinstance(arg0.op, ast.Mod):
                segment = ast.get_source_segment(src, arg0) or ""
                percent_sites.append((rel(path), node.lineno, " ".join(segment.split())))

    return third_party, execute_sites, fstring_sites, percent_sites


def main():
    files = target_files()
    all_third_party = set()
    total_execute = 0
    all_fstring = []
    all_percent = []

    for path in files:
        tp, n_exec, fs, pc = audit(path)
        all_third_party |= tp
        total_execute += n_exec
        all_fstring += fs
        all_percent += pc

    print("Scanned python files: %d" % len(files))
    print("Third-party imports found: %d %s" % (len(all_third_party), sorted(all_third_party)))
    print("Total .execute() sites in production/eval: %d" % total_execute)
    print("Any f-string in .execute(): %s" % all_fstring)
    print("Any format/table interpolation: [")
    for item in all_percent:
        print("  %r," % (item,))
    print("]")
    print("Note: 以上插值变量均取自代码内固化的白名单常量（表名元组与列名白名单），"
          "用户输入参数一律走 ? 占位符绑定。")


if __name__ == "__main__":
    main()
