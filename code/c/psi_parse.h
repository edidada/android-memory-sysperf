#ifndef PSI_PARSE_H
#define PSI_PARSE_H

#include <stdint.h>

/* 一行 PSI 数据（对应 /proc/pressure/memory 的 some 或 full 行） */
typedef struct {
    double avg10;
    double avg60;
    double avg300;
    uint64_t total_us;
    int present;
} psi_line_t;

typedef struct {
    psi_line_t some;
    psi_line_t full;
} psi_snapshot_t;

/*
 * 解析 /proc/pressure/memory 格式的文本（可多行）。
 * 返回成功识别的行数（0~2）；非法行被跳过。
 */
int parse_psi_text(const char *text, psi_snapshot_t *out);

#endif /* PSI_PARSE_H */
