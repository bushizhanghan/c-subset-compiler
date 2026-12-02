# -*- coding: utf-8 -*-
"""edge_test_v5: 又一轮 gcc 对照边界用例。

目标：找前四轮没覆盖的语言角落。
覆盖：多维指针与数组指针、字符串操作角落、递归结构（链表）、
typedef 密集使用、位域式操作、格式化输出角落、qsort 风格
函数指针回调、宏密集、sizeof 结构体、深层嵌套控制流、
字符串反转原地、矩阵乘法、素数筛、字符分类、参数求值顺序、
unsigned 运算、强制转换链、多维数组指针传递。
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


# 1. 链表：struct 自引用指针 + malloc 风格（静态节点数组模拟）
case("linked_list", r"""
#include <stdio.h>
struct Node { int val; struct Node *next; };
int main() {
    struct Node a, b, c;
    a.val = 1; b.val = 2; c.val = 3;
    a.next = &b; b.next = &c; c.next = 0;
    struct Node *p = &a;
    while (p != 0) {
        printf("%d ", p->val);
        p = p->next;
    }
    printf("\n");
    return 0;
}
""")

# 2. typedef struct + typedef 基本类型
case("typedef_chain", r"""
#include <stdio.h>
typedef int myint;
typedef myint *myptr;
struct Point { int x; int y; };
typedef struct Point PointT;
typedef PointT *PointPtr;
int main() {
    myint a = 5;
    myptr p = &a;
    PointT pt = {3, 4};
    PointPtr q = &pt;
    printf("%d %d %d\n", *p, q->x, q->y);
    return 0;
}
""")

# 3. 二维数组按行传参（int (*a)[3]）
case("matrix_ptr_param", r"""
#include <stdio.h>
int rowsum(int (*a)[3], int rows) {
    int total = 0;
    for (int i = 0; i < rows; i++)
        for (int j = 0; j < 3; j++)
            total += a[i][j];
    return total;
}
int main() {
    int m[2][3] = {{1,2,3},{4,5,6}};
    printf("%d\n", rowsum(m, 2));
    return 0;
}
""")

# 4. 矩阵乘法（3x3）
case("matrix_mul", r"""
#include <stdio.h>
int main() {
    int a[2][2] = {{1,2},{3,4}};
    int b[2][2] = {{5,6},{7,8}};
    int c[2][2];
    for (int i = 0; i < 2; i++)
        for (int j = 0; j < 2; j++) {
            c[i][j] = 0;
            for (int k = 0; k < 2; k++)
                c[i][j] += a[i][k] * b[k][j];
        }
    for (int i = 0; i < 2; i++)
        printf("%d %d\n", c[i][0], c[i][1]);
    return 0;
}
""")

# 5. 原地字符串反转
case("str_reverse", r"""
#include <stdio.h>
#include <string.h>
int main() {
    char s[] = "abcdefg";
    int n = strlen(s);
    for (int i = 0; i < n/2; i++) {
        char t = s[i];
        s[i] = s[n-1-i];
        s[n-1-i] = t;
    }
    printf("%s %d\n", s, (int)strlen(s));
    return 0;
}
""")

# 6. 素数筛
case("sieve", r"""
#include <stdio.h>
int main() {
    int n = 30;
    int prime[31];
    for (int i = 0; i <= n; i++) prime[i] = 1;
    prime[0] = 0; prime[1] = 0;
    for (int i = 2; i * i <= n; i++)
        if (prime[i])
            for (int j = i * i; j <= n; j += i)
                prime[j] = 0;
    int count = 0;
    for (int i = 2; i <= n; i++) if (prime[i]) count++;
    printf("%d\n", count);
    return 0;
}
""")

# 7. 函数指针回调（qsort 风格比较器）
case("func_ptr_callback", r"""
#include <stdio.h>
int cmp_desc(int a, int b) { return a > b; }
void bubble(int *v, int n, int (*cmp)(int, int)) {
    for (int i = 0; i < n-1; i++)
        for (int j = 0; j < n-1-i; j++)
            if (cmp(v[j], v[j+1])) {
                int t = v[j]; v[j] = v[j+1]; v[j+1] = t;
            }
}
int main() {
    int v[5] = {3, 1, 4, 1, 5};
    bubble(v, 5, cmp_desc);
    for (int i = 0; i < 5; i++) printf("%d ", v[i]);
    printf("\n");
    return 0;
}
""")

# 8. 字符分类统计（ctype 风格手写）
case("char_classify", r"""
#include <stdio.h>
int main() {
    char text[] = "Hello, World 123!";
    int upper = 0, lower = 0, digit = 0, other = 0;
    for (int i = 0; text[i] != '\0'; i++) {
        char c = text[i];
        if (c >= 'A' && c <= 'Z') upper++;
        else if (c >= 'a' && c <= 'z') lower++;
        else if (c >= '0' && c <= '9') digit++;
        else other++;
    }
    printf("%d %d %d %d\n", upper, lower, digit, other);
    return 0;
}
""")

# 9. unsigned 溢出回绕
case("unsigned_wrap", r"""
#include <stdio.h>
int main() {
    unsigned int u = 4294967295u;
    u = u + 1;
    printf("%u\n", u);
    unsigned int v = 7;
    printf("%u\n", v - 10);
    return 0;
}
""")

# 10. 强制转换链 int→char→int 截断
case("cast_chain", r"""
#include <stdio.h>
int main() {
    int big = 300;
    char c = (char)big;
    int back = (int)c;
    printf("%d\n", back);
    int neg = -1;
    unsigned int u = (unsigned int)neg;
    printf("%u\n", u);
    return 0;
}
""")

# 11. 宏密集（含带参宏）
case("macro_heavy", r"""
#include <stdio.h>
#define MAX(a, b) ((a) > (b) ? (a) : (b))
#define SQUARE(x) ((x) * (x))
#define PI 3.14159f
int main() {
    printf("%d %d\n", MAX(3, 7), SQUARE(5));
    int i = 1;
    printf("%d\n", MAX(i++, 5));
    printf("%.2f\n", PI);
    return 0;
}
""")

# 12. sizeof 结构体与对齐相关
case("sizeof_struct", r"""
#include <stdio.h>
struct S1 { char a; int b; char c; };
struct S2 { int b; char a; char c; };
int main() {
    printf("%d %d\n", (int)sizeof(struct S1), (int)sizeof(struct S2));
    return 0;
}
""")

# 13. 深层嵌套控制流
case("deep_nest", r"""
#include <stdio.h>
int main() {
    int count = 0;
    for (int i = 0; i < 3; i++) {
        int j = i;
        while (j >= 0) {
            do {
                if (j % 2 == 0) {
                    switch (j) {
                        case 0: count += 1; break;
                        case 2: count += 10; break;
                        default: count += 100;
                    }
                } else {
                    count += 1000;
                }
                j--;
            } while (j > i - 2 && j >= 0);
            j--;
        }
    }
    printf("%d\n", count);
    return 0;
}
""")

# 14. 字符串数字解析（strtod 风格手写浮点）
case("str_to_float", r"""
#include <stdio.h>
int main() {
    char s[] = "3.14159";
    float result = 0.0f;
    float frac = 0.0f;
    int i = 0, dot = -1;
    while (s[i] >= '0' && s[i] <= '9') {
        result = result * 10 + (s[i] - '0');
        i++;
    }
    if (s[i] == '.') {
        i++;
        float scale = 0.1f;
        while (s[i] >= '0' && s[i] <= '9') {
            frac = frac + (s[i] - '0') * scale;
            scale = scale * 0.1f;
            i++;
        }
    }
    result = result + frac;
    printf("%.5f\n", result);
    return 0;
}
""")

# 15. 逗号表达式与复合赋值混合
case("comma_compound2", r"""
#include <stdio.h>
int main() {
    int a = 0, b = 0, c = 0;
    for (int i = 0; i < 3; i++)
        a = (b += 2, c += 3, b + c);
    printf("%d %d %d\n", a, b, c);
    int x = (1, 2, 3);
    printf("%d\n", x);
    return 0;
}
""")

# 16. 多维数组与指针算术（p + k 跳列）
case("ptr_columns", r"""
#include <stdio.h>
int main() {
    int m[3][2] = {{1,2},{3,4},{5,6}};
    int *p = &m[0][0];
    printf("%d %d %d\n", *(p+2), *(p+3), *(p+5));
    int (*row)[2] = m;
    printf("%d %d\n", row[1][0], (*(row+2))[1]);
    return 0;
}
""")

# 17. scanf 浮点与混合类型
case("scanf_float", r"""
#include <stdio.h>
int main() {
    float f;
    int n;
    scanf("%f %d", &f, &n);
    printf("%.2f %d\n", f, n * 2);
    return 0;
}
""", "2.5 21\n")

# 18. 二进制半加器（位运算组合）
case("bit_half_adder", r"""
#include <stdio.h>
int main() {
    for (int a = 0; a <= 1; a++)
        for (int b = 0; b <= 1; b++)
            printf("%d%d ", a & b, a ^ b);
    printf("\n");
    int x = 0b1010;
    int y = 0b0110;
    printf("%d %d %d\n", x & y, x | y, x ^ y);
    return 0;
}
""")

# 19. 局部数组部分初始化 + 全局数组修改
case("partial_init_global_mod", r"""
#include <stdio.h>
int g[5] = {10, 20, 30};
int main() {
    int local[4] = {1};
    g[3] = 40;
    for (int i = 0; i < 5; i++) printf("%d ", g[i]);
    printf("\n");
    for (int i = 0; i < 4; i++) printf("%d ", local[i]);
    printf("\n");
    return 0;
}
""")

# 20. strcmp/strncmp/strchr 组合
case("str_func_combo", r"""
#include <stdio.h>
#include <string.h>
int main() {
    char a[] = "hello world";
    char b[] = "hello";
    printf("%d %d\n", (int)(strncmp(a, b, 5) == 0), (int)strcmp(b, "hellp") < 0);
    char *p = strchr(a, 'w');
    if (p) printf("%s\n", p);
    return 0;
}
""")


def run_gcc(src, stdin):
    d = tempfile.mkdtemp()
    cp = os.path.join(d, "ref.c")
    ep = os.path.join(d, "ref.exe")
    with open(cp, "w", encoding="utf-8") as f:
        f.write(src)
    r = subprocess.run(["gcc", "-w", "-O0", "-o", ep, cp],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode:
        return ("BUILD FAIL", r.stderr)
    try:
        p = subprocess.run([ep], input=stdin, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=8)
        return (p.stdout.replace("\r\n", "\n"), p.returncode)
    except subprocess.TimeoutExpired:
        return ("TIMEOUT", -1)


def run_csub(src, stdin):
    try:
        asm, _ = compile_source(src)
    except Exception as ex:
        return ("BUILD FAIL", str(ex))
    d = tempfile.mkdtemp()
    sp = os.path.join(d, "m.s")
    ep = os.path.join(d, "m.exe")
    with open(sp, "w", encoding="utf-8") as f:
        f.write(asm)
    r = subprocess.run(["gcc", "-o", ep, sp], capture_output=True, text=True,
                      encoding="utf-8", errors="replace")
    if r.returncode:
        return ("BUILD FAIL", r.stderr[:400])
    try:
        p = subprocess.run([ep], input=stdin, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=8)
        return (p.stdout.replace("\r\n", "\n"), p.returncode)
    except subprocess.TimeoutExpired:
        return ("TIMEOUT", -1)


def main():
    npass = 0
    for name, src, stdin in CASES:
        g_out, g_rc = run_gcc(src, stdin)
        c_out, c_rc = run_csub(src, stdin)
        ok = (g_out == c_out and g_rc == c_rc)
        print(("  [ok] " if ok else "[FAIL] ") + name)
        if not ok:
            print("      gcc : " + repr(g_out) + " rc=" + str(g_rc))
            print("      csub: " + repr(c_out) + " rc=" + str(c_rc))
        npass += ok
    print("\n边界测试: %d/%d 一致" % (npass, len(CASES)))
    return 0 if npass == len(CASES) else 1


if __name__ == "__main__":
    sys.exit(main())
