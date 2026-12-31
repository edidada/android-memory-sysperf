#include "psi_parse.h"

#include <stdio.h>
#include <string.h>

static int parse_line(const char *line, psi_snapshot_t *out) {
    char kind[16];
    double avg10 = 0.0;
    double avg60 = 0.0;
    double avg300 = 0.0;
    unsigned long long total = 0;

    int matched = sscanf(line, "%15s avg10=%lf avg60=%lf avg300=%lf total=%llu",
                         kind, &avg10, &avg60, &avg300, &total);
    if (matched != 5) {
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
    int count = 0;
    const char *cursor = text;

    while (cursor != NULL && *cursor != '\0') {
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
