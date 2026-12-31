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
 * 健壮性约定：
 *   - out 为 NULL 或 text 为 NULL 时返回 0，不解引用空指针；
 *   - 每次调用都会先把 *out 清零，不依赖调用方预先 memset；
 *   - 行尾只允许空白字符，数字后粘连垃圾字符（如 total=100abc）视为非法行。
 */
int parse_psi_text(const char *text, psi_snapshot_t *out);

#endif /* PSI_PARSE_H */
