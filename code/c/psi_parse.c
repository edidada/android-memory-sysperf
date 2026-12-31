#include "psi_parse.h"

#include <ctype.h>
#include <stdio.h>
#include <string.h>

static int parse_line(const char *line, psi_snapshot_t *out) {
    char kind[16];
    double avg10 = 0.0;
    double avg60 = 0.0;
    double avg300 = 0.0;
    unsigned long long total = 0;
    int consumed = 0;

    /*
     * 末尾的 " %n" 记录实际消费到的位置：若数字后粘连了垃圾字符
     * （如 total=100abc），sscanf 仍会返回全部字段命中，但 %n 停在
     * 数字末尾，后续非空白残留即可判定该行非法。
     * 注意：%n 命中时也会计入返回值，因此用 matched < 5 判断而不是 != 5。
     */
    int matched = sscanf(line, "%15s avg10=%lf avg60=%lf avg300=%lf total=%llu %n",
                         kind, &avg10, &avg60, &avg300, &total, &consumed);
    if (matched < 5 || consumed <= 0) {
        return 0;
    }
    const char *rest = line + consumed;
    while (*rest != '\0' && isspace((unsigned char)*rest)) {
        rest++;
    }
    if (*rest != '\0') {
        return 0;
    }

    psi_line_t *target = NULL;
    if (strcmp(kind, "some") == 0) {
        target = &out->some;
    } else if (strcmp(kind, "full") == 0) {
        target = &out->full;
    } else {
        return 0;
    }

    target->avg10 = avg10;
    target->avg60 = avg60;
    target->avg300 = avg300;
    target->total_us = (uint64_t)total;
    target->present = 1;
    return 1;
}

int parse_psi_text(const char *text, psi_snapshot_t *out) {
    if (out == NULL) {
        return 0;
    }
    /* 自动清零，不依赖调用方先 memset；空输入/全非法行时呈现全 0 快照 */
    memset(out, 0, sizeof(*out));
    if (text == NULL) {
        return 0;
    }

    int count = 0;
    const char *cursor = text;

    while (*cursor != '\0') {
        const char *newline = strchr(cursor, '\n');
        size_t len = (newline != NULL) ? (size_t)(newline - cursor) : strlen(cursor);
        char buffer[256];

        if (len > 0 && len < sizeof(buffer)) {
            memcpy(buffer, cursor, len);
            buffer[len] = '\0';
            count += parse_line(buffer, out);
        }

        if (newline == NULL) {
            break;
        }
        cursor = newline + 1;
    }

    return count;
}
