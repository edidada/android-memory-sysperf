#include "psi_parse.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void print_line(const char *label, const psi_line_t *line) {
    printf("%s: avg10=%.2f avg60=%.2f avg300=%.2f total_us=%llu\n",
           label, line->avg10, line->avg60, line->avg300,
           (unsigned long long)line->total_us);
}

static void usage(const char *prog) {
    printf("用法: %s [psi文件路径] [some avg10 阈值]\n", prog);
    printf("默认读取 /proc/pressure/memory；avg10 >= 阈值时输出 PRESSURE 并返回 1。\n");
    printf("阈值必须是非负数（0 表示只要 some 存在且 avg10 >= 0 即报警）；\n");
    printf("返回码：0=OK，1=PRESSURE，2=参数/文件/解析错误。\n");
}

/* 严格解析非负浮点数：拒绝空串、尾部垃圾（"10x"）、负数与溢出 */
static int parse_threshold(const char *raw, double *out) {
    if (raw == NULL || *raw == '\0') {
        return 0;
    }
    char *end = NULL;
    errno = 0;
    double value = strtod(raw, &end);
    if (end == raw || end == NULL || *end != '\0') {
        return 0;
    }
    if (errno == ERANGE || value < 0.0) {
        return 0;
    }
    *out = value;
    return 1;
}

int main(int argc, char **argv) {
    const char *path = "/proc/pressure/memory";
    double threshold = 0.0;
    int has_threshold = 0;

    if (argc > 3) {
        fprintf(stderr, "参数过多\n");
        usage(argv[0]);
        return 2;
    }
    if (argc > 1 && strcmp(argv[1], "--help") == 0) {
        usage(argv[0]);
        return 0;
    }
    if (argc > 1) {
        path = argv[1];
    }
    if (argc > 2) {
        if (!parse_threshold(argv[2], &threshold)) {
            fprintf(stderr, "无效阈值: %s（需为非负数，例如 10.0 或 0）\n", argv[2]);
            usage(argv[0]);
            return 2;
        }
        has_threshold = 1;
    }

    FILE *fp = fopen(path, "r");
    if (fp == NULL) {
        perror(path);
        return 2;
    }

    char buf[1024];
    size_t n = fread(buf, 1, sizeof(buf) - 1, fp);
    fclose(fp);
    buf[n] = '\0';

    psi_snapshot_t snap;
    memset(&snap, 0, sizeof(snap));
    if (parse_psi_text(buf, &snap) == 0) {
        fprintf(stderr, "无法从 %s 解析 PSI 文本\n", path);
        return 2;
    }

    if (snap.some.present) {
        print_line("some", &snap.some);
    }
    if (snap.full.present) {
        print_line("full", &snap.full);
    }

    if (has_threshold && snap.some.present && snap.some.avg10 >= threshold) {
        printf("PRESSURE\n");
        return 1;
    }
    printf("OK\n");
    return 0;
}
