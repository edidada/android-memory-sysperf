#include "psi_parse.h"

#include <stdio.h>
#include <string.h>

static int failures = 0;
static int checks = 0;

static void check(int cond, const char *msg, int line) {
    checks++;
    if (!cond) {
        failures++;
        printf("FAIL (line %d): %s\n", line, msg);
    }
}

static int nearly_equal(double a, double b) {
    double diff = a - b;
    return diff < 1e-9 && diff > -1e-9;
}

int main(void) {
    const char *sample =
        "some avg10=1.23 avg60=0.45 avg300=0.10 total=12345678\n"
        "full avg10=0.00 avg60=0.01 avg300=0.00 total=54321\n";

    psi_snapshot_t snap;
    memset(&snap, 0, sizeof(snap));
    int count = parse_psi_text(sample, &snap);

    check(count == 2, "应解析出 2 行", __LINE__);
    check(snap.some.present == 1, "some 应存在", __LINE__);
    check(nearly_equal(snap.some.avg10, 1.23), "some avg10", __LINE__);
    check(nearly_equal(snap.some.avg60, 0.45), "some avg60", __LINE__);
    check(nearly_equal(snap.some.avg300, 0.10), "some avg300", __LINE__);
    check(snap.some.total_us == 12345678ULL, "some total_us", __LINE__);
    check(snap.full.present == 1, "full 应存在", __LINE__);
    check(snap.full.total_us == 54321ULL, "full total_us", __LINE__);

    /* 只有 some 行、且无结尾换行 */
    psi_snapshot_t only_some;
    memset(&only_some, 0, sizeof(only_some));
    count = parse_psi_text("some avg10=5.0 avg60=4.0 avg300=3.0 total=100", &only_some);
    check(count == 1, "只有 some 行应解析出 1 行", __LINE__);
    check(nearly_equal(only_some.some.avg10, 5.0), "some avg10=5.0", __LINE__);
    check(only_some.full.present == 0, "full 不应存在", __LINE__);

    /* 非法文本 */
    psi_snapshot_t bad;
    memset(&bad, 0, sizeof(bad));
    count = parse_psi_text(
        "garbage\n\nunknown avg10=1.0 avg60=1.0 avg300=1.0 total=1\n", &bad);
    check(count == 0, "非法行不应被解析", __LINE__);
    check(bad.some.present == 0 && bad.full.present == 0,
          "非法文本后 present 应为 0", __LINE__);

    if (failures == 0) {
        printf("ALL C PSI TESTS PASSED (%d checks)\n", checks);
        return 0;
    }
    printf("%d/%d C PSI TEST(S) FAILED\n", failures, checks);
    return 1;
}
