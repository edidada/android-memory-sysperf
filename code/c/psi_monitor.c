#include "psi_parse.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void print_line(const char *label, const psi_line_t *line) {
    printf("%s: avg10=%.2f avg60=%.2f avg300=%.2f total_us=%llu\n",
           label, line->avg10, line->avg60, line->avg300,
           (unsigned long long)line->total_us);
}

int main(int argc, char **argv) {
    const char *path = "/proc/pressure/memory";
    double threshold = 0.0;

    if (argc > 1 && strcmp(argv[1], "--help") == 0) {
        printf("用法: %s [psi文件路径] [some avg10 阈值]\n", argv[0]);
        printf("默认读取 /proc/pressure/memory；avg10 >= 阈值时输出 PRESSURE 并返回 1。\n");
        return 0;
    }
    if (argc > 1) {
        path = argv[1];
    }
    if (argc > 2) {
        threshold = atof(argv[2]);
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

    if (threshold > 0.0 && snap.some.present && snap.some.avg10 >= threshold) {
        printf("PRESSURE\n");
        return 1;
    }
    printf("OK\n");
    return 0;
}
