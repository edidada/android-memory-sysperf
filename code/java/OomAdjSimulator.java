import java.util.List;

/**
 * AMS 进程优先级（adj）的简化教学模型。
 *
 * <p>真实实现见 AOSP：
 * frameworks/base/services/core/java/com/android/server/am/OomAdjuster.java（computeOomAdjLocked）
 * 与 ProcessList.java 中的 *_ADJ 常量。本类只保留“条件 -> 分数”的主干，用于验证对优先级规则的理解，
 * 不覆盖 maxAdj、procState、uid 传播、绑定关系等真实细节。
 */
public final class OomAdjSimulator {

    public static final int FOREGROUND_APP_ADJ = 0;
    public static final int VISIBLE_APP_ADJ = 100;
    public static final int PERCEPTIBLE_APP_ADJ = 200;
    public static final int BACKUP_APP_ADJ = 300;
    public static final int CACHED_APP_MIN_ADJ = 900;
    public static final int CACHED_APP_MAX_ADJ = 999;

    /** 进程状态输入（都能从 App 开发视角对应上）。 */
    public static final class ProcInfo {
        public final String name;
        boolean hasForegroundActivity;
        boolean hasVisibleActivity;
        boolean isForegroundService;
        boolean isBoundByVisibleApp;
        boolean isCached;
        int lruIndex;
        long rssKb;

        public ProcInfo(String name) {
            this.name = name;
        }

        public ProcInfo foregroundActivity() {
            this.hasForegroundActivity = true;
            return this;
        }

        public ProcInfo visibleActivity() {
            this.hasVisibleActivity = true;
            return this;
        }

        public ProcInfo foregroundService() {
            this.isForegroundService = true;
            return this;
        }

        public ProcInfo boundByVisible() {
            this.isBoundByVisibleApp = true;
            return this;
        }

        public ProcInfo cached(int lruIndex) {
            this.isCached = true;
            this.lruIndex = lruIndex;
            return this;
        }

        public ProcInfo rss(long rssKb) {
            this.rssKb = rssKb;
            return this;
        }
    }

    /** 简化版 adj 计算：按优先级从高到低判断。 */
    public static int computeAdj(ProcInfo p) {
        if (p.hasForegroundActivity) {
            return FOREGROUND_APP_ADJ;
        }
        if (p.hasVisibleActivity || p.isBoundByVisibleApp) {
            return VISIBLE_APP_ADJ;
        }
        if (p.isForegroundService) {
            return PERCEPTIBLE_APP_ADJ;
        }
        if (p.isCached) {
            int adj = CACHED_APP_MIN_ADJ + Math.max(0, p.lruIndex);
            return Math.min(adj, CACHED_APP_MAX_ADJ);
        }
        // 没有任何活跃理由且未标记为缓存进程：按最低优先级处理
        return CACHED_APP_MAX_ADJ;
    }

    /**
     * 模拟 LMKD 选 victim：oom_score_adj 最大者优先；同分时取 RSS 更大者（kill_heaviest_task=true）。
     * 返回 null 表示没有可杀进程。
     */
    public static ProcInfo pickVictim(List<ProcInfo> procs) {
        ProcInfo victim = null;
        int victimAdj = Integer.MIN_VALUE;
        for (ProcInfo p : procs) {
            int adj = computeAdj(p);
            if (victim == null
                    || adj > victimAdj
                    || (adj == victimAdj && p.rssKb > victim.rssKb)) {
                victim = p;
                victimAdj = adj;
            }
        }
        return victim;
    }

    // ---------------------------------------------------------------- self tests
    private static int checks = 0;
    private static int failures = 0;

    private static void checkEquals(int expected, int actual, String msg) {
        checks++;
        if (expected != actual) {
            failures++;
            System.out.println("FAIL: " + msg + " (expected=" + expected + ", actual=" + actual + ")");
        }
    }

    private static void check(boolean cond, String msg) {
        checks++;
        if (!cond) {
            failures++;
            System.out.println("FAIL: " + msg);
        }
    }

    public static void main(String[] args) {
        checkEquals(FOREGROUND_APP_ADJ,
                computeAdj(new ProcInfo("foreground").foregroundActivity()),
                "前台 Activity -> 0");
        checkEquals(VISIBLE_APP_ADJ,
                computeAdj(new ProcInfo("visible").visibleActivity()),
                "可见 Activity -> 100");
        checkEquals(VISIBLE_APP_ADJ,
                computeAdj(new ProcInfo("bound").boundByVisible()),
                "被可见进程绑定 -> 100");
        checkEquals(PERCEPTIBLE_APP_ADJ,
                computeAdj(new ProcInfo("fgs").foregroundService()),
                "前台服务 -> 200");
        checkEquals(CACHED_APP_MIN_ADJ,
                computeAdj(new ProcInfo("cached0").cached(0)),
                "缓存进程 lru=0 -> 900");
        checkEquals(950,
                computeAdj(new ProcInfo("cached50").cached(50)),
                "缓存进程 lru=50 -> 950");
        checkEquals(CACHED_APP_MAX_ADJ,
                computeAdj(new ProcInfo("cached500").cached(500)),
                "缓存进程 lru 超界 -> 999");
        checkEquals(CACHED_APP_MAX_ADJ,
                computeAdj(new ProcInfo("idle")),
                "无活跃理由 -> 999");

        // 多条件命中时取更重要的（更小的 adj）
        checkEquals(FOREGROUND_APP_ADJ,
                computeAdj(new ProcInfo("both").foregroundActivity().foregroundService()),
                "前台 Activity + 前台服务 -> 0");
        checkEquals(VISIBLE_APP_ADJ,
                computeAdj(new ProcInfo("vf").visibleActivity().foregroundService()),
                "可见 Activity + 前台服务 -> 100");

        // pickVictim：分数最高者优先
        ProcInfo fg = new ProcInfo("fg").foregroundActivity().rss(200000);
        ProcInfo fgs = new ProcInfo("fgs").foregroundService().rss(50000);
        ProcInfo c1 = new ProcInfo("c1").cached(0).rss(30000);
        ProcInfo c2 = new ProcInfo("c2").cached(10).rss(80000);
        List<ProcInfo> all = List.of(fg, fgs, c1, c2);
        ProcInfo victim = pickVictim(all);
        check(victim != null && victim.name.equals("c2"), "pickVictim 应选 adj 最大的 c2");

        // 同分时取 RSS 更大的
        ProcInfo c3 = new ProcInfo("c3").cached(5).rss(10000);
        ProcInfo c4 = new ProcInfo("c4").cached(5).rss(90000);
        ProcInfo v2 = pickVictim(List.of(c3, c4));
        check(v2 != null && v2.name.equals("c4"), "同分应取 RSS 更大的 c4");

        check(pickVictim(List.of()) == null, "空列表返回 null");

        if (failures == 0) {
            System.out.println("ALL JAVA TESTS PASSED (" + checks + " checks)");
        } else {
            System.out.println(failures + "/" + checks + " JAVA TEST(S) FAILED");
            System.exit(1);
        }
    }
}
