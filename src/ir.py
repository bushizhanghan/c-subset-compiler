"""中间表示（三地址码 IR）生成与优化。

教学价值在于"看得见"：学生写的 a = b + c * 2 究竟变成什么，
这是《计算机系统基础》里最难讲清的部分。

IR 形式：三地址码，每条指令最多一个运算。
  t0 = c * 2
  t1 = b + t0
  a = t1

同时提供：
  - 常量折叠
  - 死代码消除
  - 生成前后对比（用于可视化差异）
"""
from dataclasses import dataclass, field
from typing import Optional

from parser import (
    Program, FuncDef, VarDecl, Block, If, While, For, Return, Break,
    Continue, ExprStmt, Num, Str, Ident, BinOp, UnOp, Assign, Call,
    Index, Member, DeclGroup, DoWhile, Switch, Case, Label, Goto,
    Ternary, InitList, StructDef, Type,
)


@dataclass
class Instr:
    op: str                 # = | + | - | * | / | % | call | return | ...
    dst: Optional[str] = None
    a1: Optional[str] = None
    a2: Optional[str] = None
    extra: str = ""
    line: int = 0

    def __str__(self):
        if self.op == "=":
            return f"{self.dst} = {self.a1}"
        if self.op in ("+", "-", "*", "/", "%", "<", ">", "<=", ">=",
                       "==", "!=", "&&", "||", "&", "|", "^", "<<", ">>"):
            return f"{self.dst} = {self.a1} {self.op} {self.a2}"
        if self.op == "neg":
            return f"{self.dst} = -{self.a1}"
        if self.op == "not":
            return f"{self.dst} = !{self.a1}"
        if self.op == "return":
            return f"return {self.a1 or ''}".rstrip()
        if self.op == "call":
            args = self.extra
            target = f"{self.dst} = " if self.dst else ""
            return f"{target}call {self.a1}({args})"
        if self.op == "if":
            return f"ifFalse {self.a1} goto {self.extra}"
        if self.op == "ifTrue":
            return f"if {self.a1} goto {self.extra}"
        if self.op == "goto":
            return f"goto {self.extra}"
        if self.op == "label":
            return f"{self.extra}:"
        if self.op == "load":
            return f"{self.dst} = {self.a1}[{self.a2}]"
        if self.op == "store":
            return f"{self.extra}[{self.a1}] = {self.a2}"
        if self.op == "addr":
            return f"{self.dst} = &{self.a1}"
        if self.op == "addrof":
            # 数组元素地址：&base[idx]
            return f"{self.dst} = &{self.a1}[{self.a2}]"
        if self.op == "deref":
            return f"{self.dst} = *{self.a1}"
        if self.op == "param":
            return f"param {self.a1}"
        if self.op == "nop":
            return "nop   ; 不支持的语法"
        return f"{self.op} {self.dst or ''} {self.a1 or ''}".strip()


# 复合赋值 -> 二元运算。a += 2 就是 a = a + 2。
COMPOUND_ASSIGN = {
    "+=": "+", "-=": "-", "*=": "*", "/=": "/", "%=": "%",
    "&=": "&", "|=": "|", "^=": "^", "<<=": "<<", ">>=": ">>",
}


def _is_char_array(vtype):
    """这个类型是不是 char 数组（可被字符串字面量初始化）。"""
    if vtype is None:
        return False
    base = (getattr(vtype, "base", "") or "").replace("struct ", "")
    if base != "char":
        return False
    return bool(getattr(vtype, "dims", None)) or \
        getattr(vtype, "array", None) is not None


def _is_struct_type(vtype):
    """这个类型是不是结构体（成员数在 dims 里，parser 的表示法）。

    parser 对 struct 类型的表示：base="struct Point"，
    成员个数挂 vtype.dims。整体赋值 q = p 必须知道宽度，
    标量 mov 只拷 4 字节（实测 struct Point q=p 只拷了 x，
    y 读出来是垃圾）。
    """
    if vtype is None:
        return False
    base = getattr(vtype, "base", "") or ""
    if not base.startswith("struct"):
        return False
    return True


def _array_total(vtype):
    """数组元素总数（所有维度乘积）。"""
    dims = getattr(vtype, "dims", None) or []
    if dims:
        n = 1
        for d in dims:
            # 空维度（char s[]="Hello" 的 [] ）是 None，
            # 长度由初始化列表推。防御掉，否则 int(None) 崩
            # （实测 char s[] 初始化直接 TypeError）。
            if d is None:
                return 0
            n *= int(d)
        return n
    a = getattr(vtype, "array", None)
    return int(a) if a else 0


def _is_array(vtype):
    """是否数组（struct 数组元素类型判别用）。"""
    return bool(getattr(vtype, "dims", None)) or \
        getattr(vtype, "array", None) is not None


def _elem_type_of(vtype):
    """数组去掉一层后的元素类型（struct 数组元素 = struct）。"""
    dims = list(getattr(vtype, "dims", None) or [])
    rest = dims[1:]
    return Type(base=vtype.base, ptr=getattr(vtype, "ptr", 0),
                dims=rest, array=(rest[0] if rest else None))


class IRGen:
    def __init__(self):
        self.code: list[Instr] = []
        self.tmp = 0
        self.label = 0
        # 数组维度表：name -> [d0, d1, ...]，用于嵌套下标拍平
        self.dims: dict = {}
        # 循环上下文栈：(continue 目标, break 目标)。
        # break/continue 必须知道自己该跳到哪一层——
        # 早期版本直接忽略它们，生成的 IR 语义是错的
        # （循环体里 break 之后仍然继续执行）。
        self.loop_stack = []
        # 临时变量 -> 常量文本，用于给 switch 的 case 标签起可读名字
        self.const_text = {}
        # 枚举成员名 -> 整数值。不带它，c = GREEN 原样透传成悬空名，
        # 全局初始化报"初值不是整数常量"（实测 enum_switch）。
        self.enum_values: dict = {}
        # 局部变量 -> vtype。struct 整体赋值（q = p）要按宽度
        # 拷贝，标量 mov 只拷 4 字节（实测 struct Point 只拷了 x）。
        self.vtypes: dict = {}
        # 当前函数名：static 局部变量改写成 fn.static.name，
        # 需要知道自己在哪个函数里。
        self.cur_func = ""
        # static 局部变量名 -> 改写后的全局名（fn.static.name）。
        # gen_expr/gen_stmt 里对 Ident 名字查这个表实现引用改写。
        self.static_map: dict = {}

    def newtmp(self):
        self.tmp += 1
        return f"t{self.tmp}"

    def newlabel(self):
        self.label += 1
        return f"L{self.label}"

    def emit(self, *args, **kw):
        self.code.append(Instr(*args, **kw))

    # ---- 顶层 ----
    def gen_program(self, prog: Program):
        # 枚举常量表先挂上：任何表达式生成都可能用到
        self.enum_values = dict(getattr(prog, "enum_values", {}) or {})
        # 结构体成员名表（按声明顺序）：struct 初始化列表
        # {3, 4} 要按位置映射到成员名 x/y。
        self._struct_members = {}
        for d in prog.decls:
            if isinstance(d, StructDef):
                tag = getattr(d, "tag", "") or ""
                names = [mname for _, mname in
                         (getattr(d, "members", None) or [])]
                # 空成员表不能覆盖已有布局：`struct Point {..};`
                # 之后再来 `typedef struct Point PointT;`，
                # 后者的 StructDef 没带成员体，会把 Point 的成员
                # 表清空（实测 typedef_chain 报「没有成员 '0'」）。
                if tag and names:
                    self._struct_members[tag] = names
                elif tag and tag not in self._struct_members:
                    self._struct_members[tag] = names
                for alias, _ty in (getattr(d, "typedefs", None) or []):
                    if names:
                        self._struct_members[alias] = names
        # 全局变量必须先进 IR：否则后端看不到初始化处，
        # 函数里引用全局变量时会去读一块未初始化的栈内存。
        # 早期版本只遍历函数，全局声明整个丢掉，
        # 表现为 `int g = 5; return g;` 的 IR 里根本没有 g 的定义。
        for d in prog.decls:
            if isinstance(d, VarDecl):
                self.emit("label", extra=f"global {d.name}")
                self.gen_vardecl(d)
                self.emit("label", extra=f"end global {d.name}")
            elif isinstance(d, DeclGroup):
                for vd in d.decls:
                    self.emit("label", extra=f"global {vd.name}")
                    self.gen_vardecl(vd)
                    self.emit("label", extra=f"end global {vd.name}")
        for d in prog.decls:
            if isinstance(d, FuncDef) and d.body is not None:
                # 形参的维度也要登记：int f(int a[][3]) 的 a 退化成
                # int(*)[3]，dims=[3] 是行宽。不登记的话 _flatten_index
                # 拍平不了，二维数组参数访问错位（实测 sum2 得 18 而非 21）。
                for p in d.params:
                    if isinstance(p, (tuple, list)) and len(p) == 2:
                        ty, pn = p
                        pn = getattr(pn, "name", pn)
                        pd = getattr(ty, "dims", None)
                        if pn and pd:
                            self.dims[pn] = list(pd)
                self.emit("label", extra=f"func {d.name}")
                self.cur_func = d.name
                self.gen_block(d.body, new_scope=False)
                self.cur_func = None
                self.emit("label", extra=f"end func {d.name}")
        return self.code

    def gen_block(self, blk: Block, new_scope=True):
        for s in blk.stmts:
            self.gen_stmt(s)

    def gen_stmt(self, s):
        if isinstance(s, DeclGroup):
            for vd in s.decls:
                self.gen_vardecl(vd)
        elif isinstance(s, VarDecl):
            self.gen_vardecl(s)
        elif isinstance(s, Block):
            self.gen_block(s)
        elif isinstance(s, If):
            cond = self.gen_expr(s.cond)
            lelse = self.newlabel()
            self.emit("if", a1=cond, extra=lelse, line=s.line)
            self.gen_stmt(s.then)
            if s.els is not None:
                lend = self.newlabel()
                self.emit("goto", extra=lend)
                self.emit("label", extra=lelse)
                self.gen_stmt(s.els)
                self.emit("label", extra=lend)
            else:
                self.emit("label", extra=lelse)
        elif isinstance(s, While):
            ltop = self.newlabel()
            lend = self.newlabel()
            self.emit("label", extra=ltop)
            cond = self.gen_expr(s.cond)
            self.emit("if", a1=cond, extra=lend)
            self.loop_stack.append((ltop, lend))
            self.gen_stmt(s.body)
            self.loop_stack.pop()
            self.emit("goto", extra=ltop)
            self.emit("label", extra=lend)
        elif isinstance(s, DoWhile):
            ltop = self.newlabel()
            lend = self.newlabel()
            lcont = self.newlabel()
            self.emit("label", extra=ltop)
            self.loop_stack.append((lcont, lend))
            self.gen_stmt(s.body)
            self.loop_stack.pop()
            self.emit("label", extra=lcont)
            cond = self.gen_expr(s.cond)
            # do-while 的语义是"条件为真则继续循环"，回边必须用 ifTrue。
            # 早期写成 emit("if")（即 ifFalse），极性反了：
            # 条件为假时反而跳回去，dowhile_basic 的 raw IR 直接就是错的
            # （实测 raw=0 而 gcc=6，静态即可确诊）。
            self.emit("ifTrue", a1=cond, extra=ltop)
            self.emit("label", extra=lend)
        elif isinstance(s, For):
            if s.init is not None:
                self.gen_stmt(s.init) if isinstance(
                    s.init, (VarDecl, DeclGroup, ExprStmt)) \
                    else self.gen_expr(s.init)
            ltop = self.newlabel()
            lend = self.newlabel()
            lcont = self.newlabel()
            self.emit("label", extra=ltop)
            if s.cond is not None:
                cond = self.gen_expr(s.cond)
                self.emit("if", a1=cond, extra=lend)
            self.loop_stack.append((lcont, lend))
            self.gen_stmt(s.body)
            self.loop_stack.pop()
            self.emit("label", extra=lcont)
            if s.step is not None:
                self.gen_expr(s.step)
            self.emit("goto", extra=ltop)
            self.emit("label", extra=lend)
        elif isinstance(s, Return):
            if s.value is not None:
                v = self.gen_expr(s.value)
                self.emit("return", a1=v, line=s.line)
            else:
                self.emit("return", line=s.line)
        elif isinstance(s, ExprStmt):
            self.gen_expr(s.expr)
        elif isinstance(s, Break):
            # 跳到最内层循环的 break 目标。
            # 早期版本直接忽略，导致 break 之后的代码在 IR 里仍会执行，
            # 语义与源码不符。
            if self.loop_stack:
                self.emit("goto", extra=self.loop_stack[-1][1], line=s.line)
        elif isinstance(s, Continue):
            if self.loop_stack:
                self.emit("goto", extra=self.loop_stack[-1][0], line=s.line)
        elif isinstance(s, Switch):
            self.gen_switch(s)
        elif isinstance(s, Case):
            if s.value is not None:
                self.emit("label", extra=f"case {self.gen_expr(s.value)}")
            if s.stmt is not None:
                self.gen_stmt(s.stmt)
        elif isinstance(s, Label):
            self.emit("label", extra=s.name)
        elif isinstance(s, Goto):
            self.emit("goto", extra=s.name)


    def gen_switch(self, s: Switch):
        """switch 生成：依次比较后跳到对应 case 标签。

        switch 里的 break 要跳到 switch 之后，所以也压一个
        loop_stack 条目（continue 目标给 None，用不到）。
        """
        lend = self.newlabel()
        val = self.gen_expr(s.expr)
        cases = [c for c in s.body.stmts if isinstance(c, Case)]

        # 关键：case 的值只能求值一次，并把结果文本缓存下来给两处复用。
        # 早期版本在"分发"和"展开"两轮里各调一次 gen_expr(c.value)，
        # 若 case 值是表达式（如 case 1+1），两次会生成不同的临时变量，
        # 于是分发处 goto case_t2_L1、展开处却是 case_t4_L1 —— 标签悬空，
        # 生成的 IR 根本不可执行（switch_neg_expr 实测如此）。
        label_of = []          # 与 cases 一一对应：标签名 或 None（default）
        val_of = {}            # 标签名 -> 已求值的常量文本，供比较复用
        default_label = lend
        for c in cases:
            if c.value is None:
                label_of.append(None)
                default_label = f"case_default_{lend}"
            else:
                cv = self.gen_expr(c.value)
                lab = f"case_{cv}_{lend}"
                label_of.append(lab)
                val_of[lab] = cv

        # 先分发
        for c, lab in zip(cases, label_of):
            if c.value is None:
                continue
            cv = self.gen_expr(c.value) if False else None   # 只用缓存的标签
            t = self.newtmp()
            self.emit("==", dst=t, a1=val, a2=lab.split("_")[1])
            self.emit("ifTrue", a1=t, extra=lab)
        self.emit("goto", extra=default_label)

        # 再展开各分支，标签严格复用上面缓存的名字
        self.loop_stack.append((None, lend))
        for c, lab in zip(cases, label_of):
            self.emit("label", extra=lab if lab else f"case_default_{lend}")
            if c.stmt is not None:
                self.gen_stmt(c.stmt)
        self.loop_stack.pop()
        self.emit("label", extra=lend)
    def gen_vardecl(self, vd: VarDecl):
        # static 局部：改写成全局名，初始化提升到全局段。
        # 必须在任何其他处理之前（dims/vtypes 登记也要用新名，
        # 否则函数体里引用的还是栈名）。
        if getattr(vd.vtype, "storage", "") == "static" \
                and self.cur_func and self.cur_func not in (
                    "global",):
            self._static_name(vd)
            return
        # 记录数组维度，供嵌套下标拍平用。
        # 防御：函数指针数组 int (*ops[2])(int,int) 的 dims 可能是
        # 标量而非 list（parser 对函数指针维度的表示不同），
        # 直接 len() 会 TypeError（实测）。
        dims = getattr(vd.vtype, "dims", None)
        if isinstance(dims, int):
            dims = [dims]
        elif not isinstance(dims, (list, tuple)):
            dims = None
        if dims and len(dims) > 1:
            self.dims[vd.name] = list(dims)
        # 登记类型，struct 整体赋值用
        if vd.vtype is not None:
            self.vtypes[vd.name] = vd.vtype
        # struct 初始化列表：struct Point p = {3, 4};
        # 走通用路径会变成 store p[0]=3 —— 后端不认（p 不是数组）。
        # 改成：把扁平值按成员偏移 setmem 写入。
        # struct 数组 struct Stu a[2]={{..},{..}} 是"元素为 struct 的
        # 数组"：vtype 同时满足 _is_struct_type 和 _is_array，
        # 必须先判数组，按元素分组、基址带下标（extra="a[0]"）。
        if isinstance(vd.init, InitList) and _is_array(vd.vtype) \
                and _is_struct_type(vd.vtype):
            elem_ty = _elem_type_of(vd.vtype)
            tag = (getattr(elem_ty, "base", "") or "").replace(
                "struct ", "")
            member_names = self._struct_members.get(tag, [])
            for ei, item in enumerate(vd.init.items):
                vals = item.items if isinstance(item, InitList) else [item]
                for k, v in enumerate(vals):
                    mname = member_names[k] if k < len(member_names) \
                        else str(k)
                    self.emit("setmem", a1=self.gen_expr(v), a2=mname,
                              extra=f"{vd.name}[{ei}]", line=vd.line)
            return
        if isinstance(vd.init, InitList) and _is_struct_type(vd.vtype):
            flat = []

            def flatten(items):
                for it in items:
                    if isinstance(it, InitList):
                        flatten(it.items)
                    else:
                        flat.append(self.gen_expr(it))
            flatten(vd.init.items)
            # 成员名顺序 = 声明顺序；个数记录在 vtype.dims
            # （parser 的表示法，见 _is_struct_type 注释）
            n_members = getattr(vd.vtype, "dims", None)
            try:
                n_members = int(n_members)
            except (TypeError, ValueError):
                n_members = len(flat)
            member_names = self._struct_members.get(
                (vd.vtype.base or "").replace("struct ", ""), [])
            if not member_names:
                member_names = [str(k) for k in range(len(flat))]
            for k, v in enumerate(flat):
                mname = member_names[k] if k < len(member_names) \
                    else str(k)
                self.emit("setmem", a1=v, a2=mname, extra=vd.name,
                          line=vd.line)
            return
        # 初始化列表：int a[3] = {1,2,3};
        # 必须逐元素 store 到数组里，且 store 的目标要带上数组名。
        # 早期版本走通用路径，InitList 落到兜底 return "?"，
        # 于是生成 `a = ?`，而且 store 的 extra 是空的，不可执行。
        if isinstance(vd.init, InitList):
            # 支持嵌套初始化列表：int a[2][3]={{1,2,3},{4,5,6}};
            # 按行主序拍平成扁平下标 store（0,1,2,3,4,5）。
            # 早期直接把嵌套 InitList 当标量 gen_expr，得到字面量
            # "initlist" 存进数组，读出来是垃圾（实测边界测试）。
            flat = []

            def flatten(items, row_len):
                for it in items:
                    if isinstance(it, InitList):
                        flatten(it.items, row_len)
                    else:
                        flat.append(self.gen_expr(it))
            # 行宽 = 内层列表长度（用于跨行连续编号）
            row_len = 1
            for it in vd.init.items:
                if isinstance(it, InitList):
                    row_len = len(it.items)
                    break
            flatten(vd.init.items, row_len)
            total = _array_total(vd.vtype)
            if total <= 0:
                # int a[] = {1,2,3}：空维度，长度由初始化列表推
                total = len(flat)
                self.emit("arrayinfer", extra=vd.name, a1=str(total),
                          line=vd.line)
            for idx, v in enumerate(flat):
                self.emit("store", a1=str(idx), a2=v, extra=vd.name,
                          line=vd.line)
            # C 语义：int a[5]={1,2} 剩余元素补零。
            # 早期只写显式元素，a[2..4] 是未初始化栈，
            # 读出来随机（实测 rowsum[3]={0} 的 rowsum[1] 每次运行
            # 都不同，matrix_row_ops 三行全错）。gcc 对照打 0。
            # 补零直接用字面量 0：全局数组的初值要能当常量收集
            # （gen_global_data 只认字面量，用临时量会报"初值不是常量"）。
            for idx in range(len(flat), total):
                self.emit("store", a1=str(idx), a2="0",
                          extra=vd.name, line=vd.line)
            return
        # char s[6] = "hello"; 字符串初始化字符数组。
        # 早期走通用路径生成 `s = "hello"`（把字符串当值赋给数组名），
        # codegen 不认识，报"字符串字面量不支持"（实测全挂）。
        # 正确语义：逐字节写入 + 结尾补 \0。
        if isinstance(vd.init, Str) and _is_char_array(vd.vtype):
            text = vd.init.value
            total = _array_total(vd.vtype)
            if total <= 0:
                # char s[] = "hello"：空维度，长度由字符串推
                # （C 语义 = 字符数 + 1 个 \0）。total=0 时
                # end 会算成 -1，一个字节都不写（实测 s 全空）。
                total = len(text) + 1
                # 通过 IR 指令把推断出的长度传给 codegen 的 alloc：
                # codegen 只看到 IR 文本，拿不到 vtype
                self.emit("arrayinfer", extra=vd.name, a1=str(total),
                          line=vd.line)
            for idx, ch in enumerate(text):
                if idx >= total - 1:
                    break                   # 留 1 字节给 \0
                self.emit("store", a1=str(idx), a2=str(ord(ch)),
                          extra=vd.name, line=vd.line)
            end = min(len(text), total - 1)
            self.emit("store", a1=str(end), a2="0", extra=vd.name,
                      line=vd.line)
            return
        if vd.init is not None:
            # struct 指针初始化 struct P *q = &p：vtype 是指针，
            # _is_struct_type 只看 base 前缀会把它误判成 struct
            # 标量（base="struct P" + ptr=1），把指针赋值变成
            # structcopy 20 字节块拷（实测 conformance 结构体指针
            # 全挂）。指针就是普通赋值 = 。
            if _is_struct_type(vd.vtype) \
                    and not getattr(vd.vtype, "ptr", 0):
                if isinstance(vd.init, Ident):
                    saddr = self.newtmp()
                    self.emit("structref", dst=saddr,
                              a1=self.static_map.get(
                                  vd.init.name, vd.init.name),
                              line=vd.line)
                elif isinstance(vd.init, Index) and \
                        isinstance(vd.init.base, Ident):
                    j_idx = self.gen_expr(vd.init.idx)
                    saddr = self.newtmp()
                    self.emit("addrof", dst=saddr,
                              a1=self.static_map.get(
                                  vd.init.base.name, vd.init.base.name),
                              a2=j_idx, line=vd.line)
                else:
                    # 其他表达式（函数返回 struct 等）：值已在
                    # gen_expr 里算成临时量（ptr_names 一员），
                    # 直接 structcopy。
                    saddr = self.gen_expr(vd.init)
                self.emit("structcopy", dst=vd.name, a1=saddr,
                          line=vd.line)
                return
            v = self.gen_expr(vd.init)
            self.emit("=", dst=vd.name, a1=v, line=vd.line)

    def _static_name(self, vd: VarDecl):
        """static 局部变量的全局名：fn.static.name。

        C 语义：static 局部在 .data/.bss，生命周期是整个程序，
        初始化只做一次（进入函数不再重置）。IR 早前把它当普通
        局部，每次进函数重新 `n = 0`，计数器永远是 1
        （实测 static_local：gcc 打 3 2 1，csub 打 1 1 1）。
        改写成全局名后走 gen_global_data 机制；函数内所有引用
        也要跟着改名（gen_expr/gen_stmt 里的 name 都过
        _rename_static 查表）。
        """
        mangled = f"{self.cur_func}_static_{vd.name}"
        self.static_map[vd.name] = mangled
        # 全局段初始化（只做一次）
        self.emit("label", extra=f"global {mangled}")
        if vd.init is not None:
            v = self.gen_expr(vd.init)
            self.emit("=", dst=mangled, a1=v, line=vd.line)
        self.emit("label", extra=f"end global {mangled}")
        self.vtypes[mangled] = vd.vtype

    # ---- 表达式 ----

    def _flatten_index(self, e):
        """把 a[i][j] 拍平成 a[i*d1+j]。

        返回 (base_name, flat_idx) 或 None。
        早期嵌套下标直接 gen_expr(base) 得到值再 store，
        导致"对非数组做下标写"（实测二维数组、矩阵转置全挂）。
        """
        indices = []
        node = e
        while isinstance(node, Index):
            indices.append(node.idx)
            node = node.base
        if not isinstance(node, Ident):
            return None
        base_name = node.name
        indices.reverse()
        dims = self.dims.get(base_name)
        if not dims:
            return None
        # 两种形态：
        #   局部 int a[2][3]   dims=[2,3]，索引 2 个 -> i*3+j
        #   形参 int a[][3]    dims=[3]（退化后只剩行宽），索引 2 个
        #     -> 第一维无界，行宽就是 dims[0]，公式 i*dims[0]+j
        # 统一按"最后一个维度是行宽"处理：前面的索引依次乘后续维度。
        if len(indices) < 1:
            return None
        if len(dims) != len(indices):
            # 形参退化：dims 比索引少 1（第一维空）。
            # 用 dims[0] 当行宽，前面索引都乘它。
            if len(dims) == len(indices) - 1:
                row = dims[0]
                flat = self.gen_expr(indices[0])
                t1 = self.newtmp()
                self.emit("*", dst=t1, a1=flat, a2=str(row), line=e.line)
                acc = t1
                for k in range(1, len(indices)):
                    t2 = self.newtmp()
                    self.emit("+", dst=t2, a1=acc,
                              a2=self.gen_expr(indices[k]), line=e.line)
                    acc = t2
                return base_name, acc
            return None
        # flat = ((i0 * d1 + i1) * d2 + i2 ...)
        flat = self.gen_expr(indices[0])
        for k in range(1, len(indices)):
            t1 = self.newtmp()
            self.emit("*", dst=t1, a1=flat, a2=str(dims[k]), line=e.line)
            t2 = self.newtmp()
            self.emit("+", dst=t2, a1=t1,
                      a2=self.gen_expr(indices[k]), line=e.line)
            flat = t2
        return base_name, flat

    def gen_expr(self, e) -> str:
        if isinstance(e, Num):
            return repr(e.value) if e.is_float else str(e.value)

        if isinstance(e, Str):
            # IR 是行式文本：字面量里的换行/制表必须转义，
            # 否则一条指令被拆成多行（codegen 的 _unescape_str 负责还原）。
            s = (e.value.replace("\\", "\\\\").replace('"', '\\"')
                 .replace("\n", "\\n").replace("\t", "\\t"))
            return f'"{s}"'

        if isinstance(e, Ident):
            # 枚举成员在使用处就是 int 常量（C 语义：enum 常量
            # 与字面量同类）。折成数字后端才认识。
            if e.name in self.enum_values:
                return str(self.enum_values[e.name])
            # static 局部：引用一律用改写后的全局名
            return self.static_map.get(e.name, e.name)

        if isinstance(e, BinOp):
            # 逗号表达式：for(i=0, j=10; ...) 的初始化就是逗号。
            # 语义 = 左边求值（丢掉），返回右边。早期 emit 成 `,` 指令，
            # codegen 不认识直接报"不支持的 IR 指令"（实测多初始化全挂）。
            if e.op == ",":
                self.gen_expr(e.left)
                return self.gen_expr(e.right)
            # && 和 || 必须短路：左边为假/真时右边一个字节都不能执行。
            # 早期两边无条件求值，`a!=0 && 10/a>1` 在 a=0 时除零崩溃
            # —— gcc 的语义是右边根本不求值（实测对照）。
            if e.op in ("&&", "||"):
                # && 和 || 必须短路：左边为假/真时右边一个字节都不能执行。
                # 早期两边无条件求值，`a!=0 && 10/a>1` 在 a=0 时除零崩溃
                # —— gcc 的语义是右边根本不求值（实测对照）。
                # 另外结果必须归一成 0/1：C 里 `5 && 3` 的值是 1，
                # 不是 3。早期直接把右操作数的值当结果
                # （实测 printf("%d %d", a&&b, a||b) 打出 3 3 而非 1 1）。
                l = self.gen_expr(e.left)
                t = self.newtmp()
                res = self.newtmp()
                rzero = self.newtmp()
                rnorm = self.newtmp()
                lfail = self.newlabel()
                ldone = self.newlabel()
                if e.op == "&&":
                    # 左为假 -> 直接出 0，跳过右边
                    self.emit("if", a1=l, extra=lfail, line=e.line)
                    r = self.gen_expr(e.right)
                    # 右值归一：r != 0 ? 1 : 0
                    self.emit("!=", dst=rzero, a1=r, a2="0", line=e.line)
                    self.emit("=", dst=res, a1=rzero, line=e.line)
                    self.emit("goto", extra=ldone, line=e.line)
                    self.emit("label", extra=lfail, line=e.line)
                    self.emit("=", dst=res, a1="0", line=e.line)
                    self.emit("label", extra=ldone, line=e.line)
                else:
                    # || 左为真 -> 直接出 1；左假才算右边并归一。
                    # 跳转必须是 ifTrue（左真跳 lok 设 1）：
                    # 早期误用 if（=ifFalse），左假跳 lok 得 1、
                    # 左真落下去算右边 —— 极性整个颠倒
                    # （实测 0||0 得 1、3||0 得 0，my_atoi 的
                    # `*s=='-'||*s=='+'` 恒为真/恒为假错乱）。
                    lok = self.newlabel()
                    self.emit("ifTrue", a1=l, extra=lok, line=e.line)
                    r = self.gen_expr(e.right)
                    self.emit("!=", dst=rzero, a1=r, a2="0", line=e.line)
                    self.emit("=", dst=res, a1=rzero, line=e.line)
                    self.emit("goto", extra=ldone, line=e.line)
                    self.emit("label", extra=lok, line=e.line)
                    self.emit("=", dst=res, a1="1", line=e.line)
                    self.emit("label", extra=ldone, line=e.line)
                self.emit("=", dst=t, a1=res, line=e.line)
                return t
            l = self.gen_expr(e.left)
            r = self.gen_expr(e.right)
            t = self.newtmp()
            self.emit(e.op, dst=t, a1=l, a2=r, line=e.line)
            return t

        if isinstance(e, UnOp):
            # 自增 / 自减：++a / a++ / --a / a--。
            # 早期版本走 else 分支只做"="，即 t1 = a，
            # 变量本身完全没被写回 —— 循环里 i++ 会让 IR 死循环。
            # 这里必须真的算出新值并写回目标。
            if e.op in ("++", "--", "post++", "post--"):
                is_dec = e.op in ("--", "post--")
                is_post = e.op.startswith("post")
                operand = e.operand
                if isinstance(operand, Ident):
                    tgt = self.static_map.get(operand.name, operand.name)
                else:
                    tgt = None
                cur = self.gen_expr(operand)
                # 后缀运算必须**先**把旧值存进临时量，再改目标。
                # 早期代码把 told=cur 放在了写回之后，于是
                #   int b = a++;   ->  b 拿到的是自增后的值
                # 实测 a=5 时 b 得到 6（应为 5）。
                told = None
                if is_post:
                    told = self.newtmp()
                    self.emit("=", dst=told, a1=cur, line=e.line)
                t = self.newtmp()
                self.emit("-" if is_dec else "+", dst=t, a1=cur, a2="1",
                          line=e.line)
                if tgt is not None:
                    self.emit("=", dst=tgt, a1=t, line=e.line)
                elif isinstance(operand, UnOp) and operand.op == "*":
                    p = self.gen_expr(operand.operand)
                    self.emit("store", a1="0", a2=t, extra=p, line=e.line)
                # 表达式值：前缀返回新值；后缀返回先前存好的旧值。
                if is_post:
                    return told
                return t

            if e.op == "sizeof":
                # 用语义层算好的真实尺寸（semantic.sizeof_node 挂在节点上）。
                # 早期一律返回 4，导致 sizeof(int[10]) 也算成 4，
                # 而 sizeof(arr)/sizeof(arr[0]) 这个取数组长度的惯用法
                # 就完全失效了。
                sz = getattr(e, "size_value", None)
                if isinstance(sz, int) and sz > 0:
                    return str(sz)
                return "4"
            # &a[i]：直接算地址，不能先 load 再取临时槽的地址。
            # 早期统一走 gen_expr(operand)，生成的 IR 是
            #   load t = a[i]   <- 白读一次
            #   addr u = &t     <- 取的是临时变量地址，错
            # 于是 scanf("%d", &a[i]) 写进临时槽，数组根本没被改
            # （实测数组输入全读成垃圾值）。
            if e.op == "&" and isinstance(e.operand, Index):
                # 多维数组取址：&a[i][j] -> &a[i*d1+j]
                flat = self._flatten_index(e.operand)
                if flat is not None:
                    base_name, idx = flat
                    t = self.newtmp()
                    self.emit("addrof", dst=t, a1=base_name, a2=idx,
                              line=e.line)
                    return t
                base = self.gen_expr(e.operand.base)
                idx = self.gen_expr(e.operand.idx)
                t = self.newtmp()
                self.emit("addrof", dst=t, a1=base, a2=idx, line=e.line)
                return t
            v = self.gen_expr(e.operand)
            t = self.newtmp()
            if e.op == "-":
                self.emit("neg", dst=t, a1=v, line=e.line)
                # 记录 -常量 的可读文本，供 switch 的 case 标签使用
                try:
                    self.const_text[t] = f"-{v}"
                except Exception:
                    pass
            elif e.op == "!":
                self.emit("not", dst=t, a1=v, line=e.line)
            elif e.op == "bnot":
                self.emit("bnot", dst=t, a1=v, line=e.line)
            elif e.op == "cast":
                # 显式类型转换：(float)i / (int)f / (char)x ...
                # 早期这里没有分支，cast 落到 else 变成恒等赋值，
                # 于是 (float)7 直接把整数位 7 当浮点存 —— 输出 0.0。
                ct = getattr(e, "cast_type", None)
                cbase = (ct.base or "") if ct is not None else ""
                cptr = getattr(ct, "ptr", 0) or 0
                # 指针 cast（(char **)malloc(...) / (int *)p）：
                # 只是换类型视角，值一个字节都不能动。
                # 早期只看 cbase，`(char **)` 的 base 是 "char"
                # 命中 ftoi，把 malloc 返回的 64 位地址当浮点转整数
                # —— 得到完全错误的指针，一解引用就 0xC0000005
                # （实测 buildArray 的 ans=(char**)malloc(...)）。
                if cptr > 0:
                    self.emit("=", dst=t, a1=v, line=e.line)
                elif cbase in ("float", "double"):
                    self.emit("itof", dst=t, a1=v, line=e.line)
                elif cbase.replace("signed ", "") == "char":
                    # (char)300 = 44：先截到低 8 位再按 char 符号扩展。
                    # 早期 char 和 int 一样走 ftoi（32 位恒等），
                    # 实测 printf("%d",(char)300) 打 300，gcc 打 44。
                    self.emit("ftoi", dst=t, a1=v, line=e.line)
                    self.emit("trunc", dst=t, a1=t,
                              a2="1" if cbase != "unsigned char" else "0",
                              line=e.line)
                elif cbase in ("int", "char", "long", "short",
                               "unsigned char", "unsigned short", "unsigned",
                               "unsigned int", "unsigned long"):
                    self.emit("ftoi", dst=t, a1=v, line=e.line)
                else:
                    self.emit("=", dst=t, a1=v, line=e.line)
            elif e.op == "~":
                # 按位取反。早期没有这条分支，~x 直接落到 else
                # 变成 `t = x`（恒等），实测 printf("%d",~5) 输出 5
                # 而不是 -6。
                self.emit("bnot", dst=t, a1=v, line=e.line)
            elif e.op == "+":
                # 一元正号：无操作，但要留个临时量保证类型一致
                self.emit("=", dst=t, a1=v, line=e.line)
            elif e.op == "*":
                self.emit("deref", dst=t, a1=v, line=e.line)
            elif e.op == "&":
                self.emit("addr", dst=t, a1=v, line=e.line)
            else:
                self.emit("=", dst=t, a1=v, line=e.line)
            return t

        if isinstance(e, Assign):
            # 复合赋值：a += 2 等价于 a = a + 2。
            # 早期版本只处理 op == "="，其余复合赋值一律当成普通赋值，
            # 于是 `a += 2` 生成 `a = 2` —— 原值整个丢掉，语义是错的。
            op = e.op
            if op != "=" and op in COMPOUND_ASSIGN:
                cur = self.gen_expr(e.target)      # 读当前值
                rhs = self.gen_expr(e.value)
                t = self.newtmp()
                self.emit(COMPOUND_ASSIGN[op], dst=t, a1=cur, a2=rhs,
                          line=e.line)
                v = t
            else:
                v = self.gen_expr(e.value)

            if isinstance(e.target, Ident):
                # struct 整体赋值 q = p：按宽度逐字拷贝。
                # 标量路径只拷 4 字节，struct Point 的 y 丢了
                # （实测 struct_value_copy：q.y 读出垃圾）。
                tgt = self.static_map.get(e.target.name, e.target.name)
                tgt_ty = self.vtypes.get(e.target.name)
                src_ty = None
                if isinstance(e.value, Ident):
                    src_ty = self.vtypes.get(e.value.name)
                if (_is_struct_type(tgt_ty)
                        and not getattr(tgt_ty, "ptr", 0)
                        and _is_struct_type(src_ty or tgt_ty)):
                    self.emit("structcopy", dst=tgt, a1=v,
                              line=e.line)
                    return tgt
                self.emit("=", dst=tgt, a1=v, line=e.line)
                return tgt
            if isinstance(e.target, Index):
                # struct 数组元素整体赋值 a[0] = a[1]：
                # _flatten_index 只服务标量数组（拍平 a[i*d1+j]），
                # struct 数组元素是 20 字节的块，必须走 structcopy。
                # 早期掉进 store 标量路径只写 4 字节，name[16] 只拷
                # 前 4 字节，后半截留栈垃圾（实测 struct_sort 交换后
                # 名字乱码）。先判断元素是不是 struct。
                ty = self.vtypes.get(e.target.base.name) \
                    if isinstance(e.target.base, Ident) else None
                elem_ty = _elem_type_of(ty) if ty is not None else None
                if _is_struct_type(elem_ty):
                    # dst 侧：元素地址 = addrof(a, i)
                    i_idx = self.gen_expr(e.target.idx)
                    daddr = self.newtmp()
                    self.emit("addrof", dst=daddr, a1=e.target.base.name,
                              a2=i_idx, line=e.line)
                    # src 侧。struct 标量变量 t 的地址不能走
                    # gen_expr(Ident)（那是 load 值不是地址），
                    # 也不能 addrof(t,0)（t 不是数组，codegen 报
                    # "对非数组取元素地址"）。struct 变量的地址
                    # = 槽地址：IR 发 structref 指令，codegen
                    # 按 lea_base 语义取地址。
                    if isinstance(e.value, Ident):
                        saddr = self.newtmp()
                        self.emit("structref", dst=saddr,
                                  a1=self.static_map.get(
                                      e.value.name, e.value.name),
                                  line=e.line)
                    elif isinstance(e.value, Index) and \
                            isinstance(e.value.base, Ident):
                        j_idx = self.gen_expr(e.value.idx)
                        saddr = self.newtmp()
                        self.emit("addrof", dst=saddr,
                                  a1=e.value.base.name,
                                  a2=j_idx, line=e.line)
                    else:
                        saddr = v
                    self.emit("structcopy", dst=daddr, a1=saddr,
                              line=e.line)
                    return v
                # 多维数组 a[i][j] = v：拍平成 a[i*d1+j] 再 store
                flat = self._flatten_index(e.target)
                if flat is not None:
                    base_name, idx = flat
                    self.emit("store", a1=idx, a2=v, extra=base_name,
                              line=e.line)
                    return v
                base = self.gen_expr(e.target.base)
                idx = self.gen_expr(e.target.idx)
                self.emit("store", a1=idx, a2=v, extra=base, line=e.line)
                return v
            if isinstance(e.target, UnOp) and e.target.op == "*":
                p = self.gen_expr(e.target.operand)
                self.emit("store", a1="0", a2=v, extra=p, line=e.line)
                return v
            if isinstance(e.target, Member):
                # 结构体成员赋值：p.x = 1 / q->x = 1
                # 早期这里落到最后的 return v，赋值被整个丢掉——
                # 生成的 IR 里根本没有这条指令（实测 struct P p; p.x=1;
                # 的 IR 只剩 return p.x，赋值凭空消失）。
                # 现在生成 setmem 指令，把"结构体基址+成员名"作为
                # 两个操作数传下去，具体偏移由后端按类型布局算。
                base = self.gen_expr(e.target.base)
                self.emit("setmem", a1=v, a2=e.target.name,
                          extra=base, line=e.line)
                return v
            return v

        if isinstance(e, Call):
            # 实参求值顺序：gcc（Windows x64 ABI，实测 16.1.0 MinGW
            # `printf("%d %d %d", counter(), counter(), counter())`
            # 打 3 2 1）从右往左求值。C 标准不定序，但教学编译器
            # 以 gcc 为 ground truth，对照测试必须一致——
            # 早期从左往右求值，static_local 用例打 1 2 3 而 gcc 打
            # 3 2 1。副作用实参（自增/函数调用）顺序直接可见。
            args = [self.gen_expr(a) for a in reversed(e.args)]
            args.reverse()
            # 被调目标：普通函数名，或表达式（函数指针数组元素
            # ops[0]、指针解引用 (*fp)）。后者必须先求值成临时量，
            # 早期直接给 "?"，codegen 生成非法调用（实测
            # int (*ops[2])(int,int) 的 ops[0](3,4) 汇编报
            # invalid character '?'）。
            if isinstance(e.func, Ident):
                name = e.func.name
            else:
                name = self.gen_expr(e.func)
            t = self.newtmp()
            self.emit("call", dst=t, a1=name, extra=", ".join(args),
                      line=e.line)
            return t

        if isinstance(e, Index):
            # 多维数组 a[i][j]：拍平成 a[i*d1+j] 再 load
            flat = self._flatten_index(e)
            if flat is not None:
                base_name, idx = flat
                t = self.newtmp()
                self.emit("load", dst=t, a1=base_name, a2=idx, line=e.line)
                return t
            # 形参 int a[][3]：parser 丢第一维，dims 空无法拍平。
            # 但语义上 a[i] 是一行（指针），a[i][j] = *(a[i] + j)。
            # 用 addrof 算行地址，再对行地址做下标 load。
            # 早期直接 load a,i 把"行"当值读，t3 不是地址，
            # 再 load t3,j 报"对非数组做下标访问"（实测）。
            if isinstance(e.base, Index):
                t_addr = self.newtmp()
                b = self.gen_expr(e.base.base)
                i0 = self.gen_expr(e.base.idx)
                self.emit("addrof", dst=t_addr, a1=b, a2=i0, line=e.line)
                idx = self.gen_expr(e.idx)
                t = self.newtmp()
                self.emit("load", dst=t, a1=t_addr, a2=idx, line=e.line)
                return t
            # (*p)[i] / (*(row+2))[1]：先解引用再下标 = 直接在 p 上下标。
            # 指针指向数组时 *p 不产生新值（C 里它就是那块数组本身，
            # 语义上等于同一地址），单独发 deref 会按 4 字节把行内
            # 第一个 int 当指针读，得到野地址（实测 ptr_columns 报
            # "对非数组/非指针 't12' 做下标访问"）。
            if isinstance(e.base, UnOp) and e.base.op == "*":
                ptr = self.gen_expr(e.base.operand)
                idx = self.gen_expr(e.idx)
                t = self.newtmp()
                self.emit("load", dst=t, a1=ptr, a2=idx, line=e.line)
                return t
            base = self.gen_expr(e.base)
            idx = self.gen_expr(e.idx)
            t = self.newtmp()
            self.emit("load", dst=t, a1=base, a2=idx, line=e.line)
            return t


        if isinstance(e, Member):
            # 结构体成员读取：p.x / q->x
            # 早期直接返回 "p.x" 这种拼接字符串当操作数，后端拿不到
            # 内存布局只能报错。现在生成 getmem 指令：把结构体基址
            # 和成员名分开传，后端按类型算偏移。
            base = self.gen_expr(e.base)
            t = self.newtmp()
            self.emit("getmem", dst=t, a1=e.name, extra=base, line=e.line)
            return t

        if isinstance(e, Ternary):
            # a ? b : c —— 用条件跳转实现，两个分支都汇到同一个临时变量。
            # 早期版本没有这个分支，落到兜底的 return "?"，
            # 于是 `return x ? 10 : 20;` 生成 `return ?`，不可执行。
            lfalse = self.newlabel()
            lend = self.newlabel()
            cond = self.gen_expr(e.cond)
            self.emit("if", a1=cond, extra=lfalse)
            tv = self.gen_expr(e.then)
            t = self.newtmp()
            self.emit("=", dst=t, a1=tv, line=e.line)
            self.emit("goto", extra=lend)
            self.emit("label", extra=lfalse)
            ev = self.gen_expr(e.els)
            self.emit("=", dst=t, a1=ev, line=e.line)
            self.emit("label", extra=lend)
            return t

        if isinstance(e, InitList):
            # 表达式位置的初始化列表（如函数实参 {1,2}）——C99 复合字面量，
            # 本项目不支持。这里明确拒绝而不是生成 `a = ?` 这种
            # 看似正常、实际不可执行的指令。
            self.emit("nop", line=e.line)
            return "initlist"

        return "?"


# ---------------- 优化 ----------------

def const_fold(code: list[Instr], max_rounds=10):
    """常量折叠 + 块内常量传播。

    核心原则：**只在基本块内传播，绝不跨控制流**。

    这是被真实 bug 打回来重写的一版。旧版用一张线性推进的 consts 表，
    完全不看控制流，结果把循环体里的
        s = s + i        ->  s = 0
        i = i + 1        ->  i = 1
    直接替换成常量，循环永远不前进、累加恒为 0，表现为死循环或错误结果。
    实测 23 个程序里 13 个语义不一致、5 个死循环。

    现在的做法：
      - 遇到 label / goto / if / ifTrue / return / call 就清空常量表
        （这些是控制流边界，跨过去之后"上次看到的常量"不再可信）
      - 块内仍做迭代折叠，保证 a = 3*4; b = a + 1 能连续折到 b = 13
    """
    def is_int(s):
        if not isinstance(s, str):
            return False
        t = s.lstrip("-").lstrip("+")
        return t.isdigit()

    # 控制流边界：跨过这些指令后，之前的常量认知全部作废
    CONTROL_FLOW = {"label", "goto", "if", "ifTrue", "return"}

    total_folded = 0
    cur = list(code)
    for _ in range(max_rounds):
        out, folded = [], 0
        consts = {}                    # 仅在当前基本块内有效

        for ins in cur:
            # ---- 控制流边界：清表并原样保留 ----
            if ins.op in CONTROL_FLOW:
                # if/ifTrue 的 a1 仍可折（条件可能已是常量）
                if ins.op in ("if", "ifTrue") and ins.a1 in consts:
                    new_ins = Instr(ins.op, dst=ins.dst,
                                    a1=str(consts[ins.a1]), a2=ins.a2,
                                    extra=ins.extra, line=ins.line)
                    out.append(new_ins)
                    folded += 1
                else:
                    out.append(ins)
                consts.clear()
                continue

            # ---- 函数调用：可能改变任何内存，清表 ----
            if ins.op == "call":
                consts.clear()
                out.append(ins)
                continue

            # ---- 常量赋值：记进表 ----
            if ins.op == "=" and ins.dst and is_int(ins.a1):
                consts[ins.dst] = int(ins.a1)
                out.append(ins)
                continue

            # ---- 常量传播：x = 已知常量 ----
            if ins.op == "=" and ins.a1 in consts:
                v = consts[ins.a1]
                out.append(Instr("=", dst=ins.dst, a1=str(v), line=ins.line))
                if ins.dst:
                    consts[ins.dst] = v
                folded += 1
                continue

            # ---- 二元运算折叠 ----
            if ins.op in ("+", "-", "*", "/", "%"):
                a1 = str(consts[ins.a1]) if ins.a1 in consts else ins.a1
                a2 = str(consts[ins.a2]) if ins.a2 in consts else ins.a2

                if is_int(a1) and is_int(a2):
                    a, b = int(a1), int(a2)
                    v = None
                    try:
                        if ins.op == "+":
                            v = a + b
                        elif ins.op == "-":
                            v = a - b
                        elif ins.op == "*":
                            v = a * b
                        elif ins.op == "/":
                            v = int(a / b) if b else None
                        else:
                            v = a % b if b else None
                    except (ZeroDivisionError, ValueError):
                        v = None
                    if v is not None:
                        out.append(Instr("=", dst=ins.dst, a1=str(v),
                                         line=ins.line))
                        if ins.dst:
                            consts[ins.dst] = v
                        folded += 1
                        continue

                if a1 != ins.a1 or a2 != ins.a2:
                    out.append(Instr(ins.op, dst=ins.dst, a1=a1, a2=a2,
                                     line=ins.line))
                    folded += 1
                    continue
                # 结果不再是常量，把它从表里删掉
                if ins.dst:
                    consts.pop(ins.dst, None)
                out.append(ins)
                continue

            # ---- 其他写操作：使目标常量失效 ----
            if ins.dst:
                consts.pop(ins.dst, None)
            out.append(ins)

        cur = out
        total_folded += folded
        if folded == 0:
            break

    return cur, total_folded

def dead_code_elim(code: list[Instr]):
    """死代码消除：删掉"算出来但没人用"的临时变量赋值。

    只处理 t 开头的临时变量，不动用户变量（可能有副作用或被外部读取）。
    """
    uses = {}
    for ins in code:
        for f in (ins.a1, ins.a2):
            if f:
                uses[f] = uses.get(f, 0) + 1
        if ins.op == "call":
            for f in ins.extra.split(","):
                f = f.strip()
                if f:
                    uses[f] = uses.get(f, 0) + 1
        if ins.a1:
            uses[ins.a1] = uses.get(ins.a1, 0)

    out, removed = [], 0
    for ins in code:
        # 只删纯赋值给临时变量、且该临时变量从未被使用、且无副作用的指令
        if (ins.op == "=" and ins.dst and ins.dst.startswith("t")
                and uses.get(ins.dst, 0) == 0):
            removed += 1
            continue
        if (ins.op in ("+", "-", "*", "/", "%", "neg", "not")
                and ins.dst and ins.dst.startswith("t")
                and uses.get(ins.dst, 0) == 0):
            removed += 1
            continue
        out.append(ins)
    return out, removed


def build_cfg(code: list[Instr]):
    """构造控制流图（CFG）。

    返回 (basic_blocks, edges)：
      basic_blocks: [(起始索引, 结束索引(含), [指令...])]
      edges: {块序号: [后继块序号]}

    这是做数据流分析的前提。没有 CFG 就没法回答
    "这个变量在某点是否还活着"这类问题。
    """
    # 1) 找出所有标签位置与跳转目标
    label_pos = {}
    for idx, ins in enumerate(code):
        if ins.op == "label":
            label_pos[ins.extra] = idx

    # 2) 找块边界：标签处必开新块；跳转/返回之后也断开
    leaders = {0}
    for idx, ins in enumerate(code):
        if ins.op == "label":
            leaders.add(idx)
        if ins.op in ("goto", "if", "ifTrue", "return") and idx + 1 < len(code):
            leaders.add(idx + 1)
    leaders = sorted(x for x in leaders if x < len(code))
    if not leaders:
        return [], {}

    blocks = []
    for i, start in enumerate(leaders):
        end = (leaders[i + 1] - 1) if i + 1 < len(leaders) else len(code) - 1
        blocks.append((start, end, code[start:end + 1]))

    # 3) 建边
    idx_to_block = {}
    for bi, (s, e, _) in enumerate(blocks):
        for k in range(s, e + 1):
            idx_to_block[k] = bi

    edges = {}
    for bi, (s, e, body) in enumerate(blocks):
        nxt = []
        last = body[-1] if body else None
        if last is not None and last.op == "goto":
            tgt = label_pos.get(last.extra)
            if tgt is not None and tgt in idx_to_block:
                nxt.append(idx_to_block[tgt])
        elif last is not None and last.op in ("if", "ifTrue"):
            tgt = label_pos.get(last.extra)
            if tgt is not None and tgt in idx_to_block:
                nxt.append(idx_to_block[tgt])
            if bi + 1 < len(blocks):
                nxt.append(bi + 1)
        elif last is not None and last.op == "return":
            pass
        else:
            if bi + 1 < len(blocks):
                nxt.append(bi + 1)
        edges[bi] = nxt

    return blocks, edges


def _uses_defs(ins: Instr):
    """一条指令的 (使用集合, 定义集合)。"""
    uses, defs = set(), set()
    if ins.dst:
        defs.add(ins.dst)
    for f in (ins.a1, ins.a2):
        if f and _is_var_name(f):
            uses.add(f)
    if ins.op == "call":
        for f in ins.extra.split(","):
            f = f.strip()
            if f and _is_var_name(f):
                uses.add(f)
    if ins.op in ("label", "goto"):
        uses.clear()
    # 目标同时被使用（a = a + 1）的情况上面已覆盖
    defs.discard(None)
    return uses, defs


def _is_var_name(s: str) -> bool:
    if not s:
        return False
    if s.lstrip("-").isdigit():
        return False
    if s.startswith('"'):
        return False
    return all(ch.isalnum() or ch in "_." for ch in s)


def liveness(code: list[Instr]):
    """活跃变量分析（backward dataflow）。

    live_out[b] = union(live_in[s]) for s in succ(b)
    live_in[b]  = use[b] ∪ (live_out[b] - def[b])

    这是寄存器分配的基础，也是"为什么这句赋值没用"的判据来源。
    返回 (live_in, live_out)，键为块序号，值为变量名集合。
    """
    blocks, edges = build_cfg(code)
    if not blocks:
        return {}, {}

    use_b, def_b = [], []
    for _s, _e, body in blocks:
        u, d = set(), set()
        for ins in body:
            iu, idf = _uses_defs(ins)
            u |= (iu - d)          # 先定义后使用的，不算入口处使用
            d |= idf
        use_b.append(u)
        def_b.append(d)

    n = len(blocks)
    live_in = [set() for _ in range(n)]
    live_out = [set() for _ in range(n)]

    changed = True
    rounds = 0
    while changed and rounds < 100:      # 迭代到不动点，加上限防死循环
        changed = False
        rounds += 1
        for bi in range(n - 1, -1, -1):
            out = set()
            for s in edges.get(bi, []):
                out |= live_in[s]
            inn = use_b[bi] | (out - def_b[bi])
            if out != live_out[bi] or inn != live_in[bi]:
                live_out[bi] = out
                live_in[bi] = inn
                changed = True

    return {i: live_in[i] for i in range(n)}, {i: live_out[i] for i in range(n)}


def liveness_report(code: list[Instr]):
    """生成人类可读的活跃变量报告，用于教学展示。"""
    blocks, _edges = build_cfg(code)
    live_in, live_out = liveness(code)
    rows = []
    for bi, (s, e, body) in enumerate(blocks):
        rows.append({
            "block": bi,
            "lines": [str(i) for i in body],
            "live_in": sorted(live_in.get(bi, set())),
            "live_out": sorted(live_out.get(bi, set())),
        })
    return rows


def generate(prog: Program, optimize=True):
    """生成 IR，返回 dict 供界面展示。"""
    raw = IRGen().gen_program(prog)
    result = {
        "raw": [str(i) for i in raw],
        "raw_count": len(raw),
        "optimized": None,
        "optimized_count": None,
        "folded": 0,
        "removed": 0,
        "blocks": None,
        "liveness": None,
    }
    if optimize:
        c1, folded = const_fold(raw)
        c2, removed = dead_code_elim(c1)
        result["optimized"] = [str(i) for i in c2]
        result["optimized_count"] = len(c2)
        result["folded"] = folded
        result["removed"] = removed
        try:
            result["liveness"] = liveness_report(c2)
            result["blocks"] = len(build_cfg(c2)[0])
        except Exception:
            pass
    return result


def ir_to_text(prog: Program, optimize=True) -> str:
    r = generate(prog, optimize)
    lines = ["; ---- 优化前 ----"]
    lines += r["raw"]
    if r["optimized"] is not None:
        lines.append("")
        lines.append(f"; ---- 优化后（折叠 {r['folded']} 处，消除 {r['removed']} 条）----")
        lines += r["optimized"]
        lines.append("")
        lines.append(f"; 指令数 {r['raw_count']} -> {r['optimized_count']}")
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    from parser import parse
    src = open(sys.argv[1], encoding="utf-8").read()
    print(ir_to_text(parse(src)))
