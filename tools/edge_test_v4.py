# -*- coding: utf-8 -*-
"""edge_test_v4: 本轮精进的新边界用例（gcc 对照）。

覆盖此前测试没碰到或没系统覆盖的构造：
  enum 定义与使用 / switch-case 落空与 default / goto 循环 /
  do-while 复杂条件 / 三元运算符嵌套 / 结构体值语义 / union /
  const 数组 + sizeof 表达式 / 字符串函数 strcat memcpy strcmp /
  static 局部变量 / 复合赋值与逗号表达式 / 移位与位运算组合 /
  指针数组遍历 / 命令行无关的递归+记忆化
"""
import os
import subprocess
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

from codegen import compile_source  # noqa: E402

CASES = []


def case(name, src, stdin=""):
    CASES.append((name, src, stdin))


# 1. enum 定义 + 使用（switch 分发）
case("enum_switch", r"""
#include <stdio.h>
enum Color { RED, GREEN, BLUE };
int main() {
    enum Color c = GREEN;
    switch (c) {
        case RED:   printf("red\n"); break;
        case GREEN: printf("green\n"); break;
        case BLUE:  printf("blue\n"); break;
    }
    printf("%d %d %d\n", RED, GREEN, BLUE);
    return 0;
}
""")

# 2. switch 无匹配落 default，且 fallthrough 到 default
case("switch_default_fallthrough", r"""
#include <stdio.h>
int main() {
    int x = 9;
    switch (x) {
        case 1: printf("one\n"); break;
        case 2: printf("two\n"); break;
        default: printf("other\n");
    }
    switch (x + 1) {
        case 10: printf("ten ");
        case 11: printf("eleven\n"); break;
        default: printf("nope\n");
    }
    return 0;
}
""")

# 3. goto 构成循环
case("goto_loop", r"""
#include <stdio.h>
int main() {
    int i = 0, s = 0;
again:
    i++;
    s += i;
    if (i < 5) goto again;
    printf("%d %d\n", i, s);
    return 0;
}
""")

# 4. do-while 与复杂条件
case("do_while_cond", r"""
#include <stdio.h>
int main() {
    int n = 100, c = 0;
    do { n /= 2; c++; } while (n > 0 && c < 10);
    printf("%d %d\n", n, c);
    return 0;
}
""")

# 5. 三元运算符嵌套
case("ternary_nest", r"""
#include <stdio.h>
int main() {
    int a = 3, b = 7, c = 1;
    int m = a > b ? (a > c ? a : c) : (b > c ? b : c);
    printf("%d\n", m);
    int t = a < b ? a < c ? 10 : 20 : 30;
    printf("%d\n", t);
    return 0;
}
""")

# 6. 结构体值赋值（成员拷贝）
case("struct_value_copy", r"""
#include <stdio.h>
struct Point { int x, y; };
int main() {
    struct Point p = {3, 4};
    struct Point q;
    q = p;
    q.x = 100;
    printf("%d %d %d %d\n", p.x, p.y, q.x, q.y);
    return 0;
}
""")

# 7. union 共享存储
case("union_basic", r"""
#include <stdio.h>
union U { int i; char c; };
int main() {
    union U u;
    u.i = 0x41424344;
    printf("%c\n", u.c);
    u.c = 'Z';
    printf("%d\n", u.i);
    return 0;
}
""")

# 8. sizeof 各种表达式
case("sizeof_exprs", r"""
#include <stdio.h>
int main() {
    int a[10];
    char s[] = "hello";
    double d;
    printf("%d %d %d %d\n", (int)sizeof(a), (int)sizeof(s),
           (int)sizeof(int), (int)sizeof(char));
    printf("%d\n", (int)sizeof(d));
    return 0;
}
""")

# 9. strcat / strcmp / strcpy 组合
case("str_funcs", r"""
#include <stdio.h>
#include <string.h>
int main() {
    char a[32] = "hello";
    char b[32] = "world";
    strcat(a, " ");
    strcat(a, b);
    printf("%s %d\n", a, (int)strlen(a));
    printf("%d\n", strcmp("abc", "abd") < 0);
    printf("%d\n", strcmp("abc", "abc") == 0);
    return 0;
}
""")

# 10. static 局部变量
case("static_local", r"""
#include <stdio.h>
int counter() {
    static int n = 0;
    n++;
    return n;
}
int main() {
    printf("%d %d %d\n", counter(), counter(), counter());
    return 0;
}
""")

# 11. 逗号表达式与复合赋值
case("comma_compound", r"""
#include <stdio.h>
int main() {
    int a = 0, b = 0, c;
    c = (a = 1, b = 2, a + b);
    printf("%d %d %d\n", a, b, c);
    int x = 10;
    x += 5; x *= 2; x -= 3; x /= 4; x %= 5;
    printf("%d\n", x);
    return 0;
}
""")

# 12. 移位与位运算组合
case("shift_bits", r"""
#include <stdio.h>
int main() {
    unsigned int v = 1;
    for (int i = 0; i < 5; i++) v = v << 1 | 1;
    printf("%u\n", v);
    int m = 0xF0 | 0x0F;
    printf("%d %d %d\n", m, 0xFF & 0x3C, 0xAA ^ 0xFF);
    int neg = -8;
    printf("%d %d\n", neg >> 1, neg << 1);
    return 0;
}
""")

# 13. 指针数组遍历字符串
case("ptr_array_str", r"""
#include <stdio.h>
int main() {
    const char *words[3] = {"one", "two", "three"};
    for (int i = 0; i < 3; i++) printf("%s ", words[i]);
    printf("\n");
    return 0;
}
""")

# 14. 递归 + 记忆化（数组作缓存）
case("fib_memo", r"""
#include <stdio.h>
int memo[50];
int fib(int n) {
    if (n <= 1) return n;
    if (memo[n]) return memo[n];
    return memo[n] = fib(n - 1) + fib(n - 2);
}
int main() {
    printf("%d %d %d\n", fib(10), fib(20), fib(30));
    return 0;
}
""")

# 15. 多维数组按行处理
case("matrix_row_ops", r"""
#include <stdio.h>
int main() {
    int a[3][4];
    int v = 1;
    for (int i = 0; i < 3; i++)
        for (int j = 0; j < 4; j++)
            a[i][j] = v++;
    int rowsum[3] = {0};
    for (int i = 0; i < 3; i++)
        for (int j = 0; j < 4; j++)
            rowsum[i] += a[i][j];
    printf("%d %d %d\n", rowsum[0], rowsum[1], rowsum[2]);
    return 0;
}
""")

# 16. 结构体数组 + 冒泡排序
case("struct_sort", r"""
#include <stdio.h>
struct Stu { char name[16]; int score; };
int main() {
    struct Stu a[4] = {{"ccc", 72}, {"aaa", 95}, {"ddd", 60}, {"bbb", 88}};
    for (int i = 0; i < 3; i++)
        for (int j = 0; j < 3 - i; j++)
            if (a[j].score < a[j + 1].score) {
                struct Stu t = a[j];
                a[j] = a[j + 1];
                a[j + 1] = t;
            }
    for (int i = 0; i < 4; i++) printf("%s %d\n", a[i].name, a[i].score);
    return 0;
}
""")

# 17. 函数指针数组当跳转表
case("func_ptr_table", r"""
#include <stdio.h>
int add(int a, int b) { return a + b; }
int sub(int a, int b) { return a - b; }
int mul(int a, int b) { return a * b; }
int main() {
    int (*ops[3])(int, int) = {add, sub, mul};
    for (int i = 0; i < 3; i++) printf("%d ", ops[i](10, 3));
    printf("\n");
    return 0;
}
""")

# 18. scanf 混合格式（含 %c 前空格）
case("scanf_mixed", r"""
#include <stdio.h>
int main() {
    int a, b;
    char op;
    scanf("%d %c %d", &a, &op, &b);
    printf("%d%c%d=%d\n", a, op, b, op == '+' ? a + b : a * b);
    return 0;
}
""", "12 + 34\n")

# 19. 负数与无符号运算/取模
case("neg_unsigned_mod", r"""
#include <stdio.h>
int main() {
    int a = -7, b = 3;
    printf("%d %d\n", a / b, a % b);
    unsigned int u = 4294967290u;
    printf("%u\n", u + 10);
    printf("%d\n", -1 < 1);
    return 0;
}
""")

# 20. 字符串转整数（手动实现 atoi）
case("manual_atoi", r"""
#include <stdio.h>
int my_atoi(const char *s) {
    int sign = 1, r = 0;
    while (*s == ' ') s++;
    if (*s == '-' || *s == '+') {
        if (*s == '-') sign = -1;
        s++;
    }
    while (*s >= '0' && *s <= '9') {
        r = r * 10 + (*s - '0');
        s++;
    }
    return sign * r;
}
int main() {
    printf("%d %d %d\n", my_atoi("  -123"), my_atoi("+45"), my_atoi("999"));
    return 0;
}
""")


def run_gcc(src, stdin):
    d = tempfile.mkdtemp()
    cp = os.path.join(d, "m.c")
    ep = os.path.join(d, "m.exe")
    with open(cp, "w", encoding="utf-8") as f:
        f.write(src)
    r = subprocess.run(["gcc", "-w", "-O0", "-o", ep, cp],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return None, "gcc build fail: " + r.stderr[:200]
    try:
        p = subprocess.run([ep], input=stdin, capture_output=True,
                           text=True, timeout=10)
        return p.stdout.replace("\r\n", "\n"), p.returncode
    except subprocess.TimeoutExpired:
        return None, "timeout"


def run_csub(src, stdin):
    try:
        asm, _ = compile_source(src)
    except Exception as e:
        return None, "csub build fail: %s: %s" % (type(e).__name__, e)
    d = tempfile.mkdtemp()
    sp = os.path.join(d, "m.s")
    ep = os.path.join(d, "m.exe")
    with open(sp, "w", encoding="utf-8") as f:
        f.write(asm)
    r = subprocess.run(["gcc", "-o", ep, sp], capture_output=True,
                       text=True, timeout=60)
    if r.returncode != 0:
        return None, "asm build fail: " + r.stderr[:300]
    try:
        # encoding 明确 utf-8 + errors=replace：默认 GBK 解码遇到
        # 中文/特殊字节直接炸 reader 线程（实测 0xf9 →
        # UnicodeDecodeError，p.stdout 变 None 崩掉整个 harness）。
        p = subprocess.run([ep], input=stdin, capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=10)
        return p.stdout.replace("\r\n", "\n"), p.returncode
    except subprocess.TimeoutExpired:
        return None, "timeout"


def main():
    fails = 0
    for name, src, stdin in CASES:
        g, gr = run_gcc(src, stdin)
        c, cr = run_csub(src, stdin)
        if g == c and gr == cr:
            print("[ok]   %s" % name)
        else:
            fails += 1
            print("[FAIL] %s" % name)
            print("   gcc : %r %r" % (g, gr))
            print("   csub: %r %r" % (c, cr))
    print("\n%d/%d passed" % (len(CASES) - fails, len(CASES)))
    return fails


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
