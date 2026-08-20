# 反注入脚本 — 配置指南

## 一、统一配置位置

打开 `index.html`，找到 `<head>` 里的第一个 `<script>` 标签（内联的反注入脚本），
**只需要修改 `var CONFIG = { ... }` 这个对象**，其他代码不要动。

配置区结构如下（可直接复制追加）：

```javascript
var CONFIG = {

    // ═══════════════════════════════════════════════════════
    // 1. 关键词黑名单 —— 最常用，优先填这里
    // ═══════════════════════════════════════════════════════
    // 元素的 id、class、name、data-* 等属性包含这些词 → 强制隐藏+移除
    // 支持部分匹配：'mcai' 能匹配 'mcai-inject-bubble'
    keywords: [
        // === 已知的平台特征 ===
        'mcai-inject',          // MonkeyCode 注入气泡
        'monkeycode',           // MonkeyCode 品牌
        'monkeycode-ai',        // MonkeyCode 品牌

        // === 通用广告/追踪 ===
        'shangma', 'upma', 'branding',
        'report-modal', 'micro-widget',
        'widget-ad', 'widget-brand',
        'ad-container', 'sponsor-banner',
        'injected-', 'injected_by_',
        'promo-', 'advert-', 'adsby',

        // === 发现新的注入？在这里追加 ===
        // '新平台名', '新特征词',
    ],

    // ═══════════════════════════════════════════════════════
    // 2. 域名黑名单 —— 用于拦截外部脚本/图片/链接
    // ═══════════════════════════════════════════════════════
    // src、href、data、action 等 URL 属性包含这些域名 → 强制隐藏+移除
    // 支持部分匹配：'upma.cn' 能匹配 'https://cdn.upma.cn/xxx.js'
    domains: [
        // === 已知的平台域名 ===
        'monkeycode-ai.online',
        'monkeycode-ai',
        'mcai',

        // === 通用广告/追踪域名 ===
        'upma.cn', 'upma.com', 'shangma',
        'adsystem', 'doubleclick',
        'googlesyndication', 'googleads',
        'facebook.com/tr', 'analytics',
        'googletagmanager', 'googletag',

        // === 发现新的注入域名？在这里追加 ===
        // 'evil-cdn.com', 'tracker.example',
    ],

    // ═══════════════════════════════════════════════════════
    // 3. CSS 选择器黑名单 —— 精准打击已知元素
    // ═══════════════════════════════════════════════════════
    // 直接写 CSS 选择器，命中即隐藏+移除
    // 适合：已知固定 id/class 的注入元素
    selectors: [
        '#mcai-inject-bubble',
        '[id*="mcai-inject"]',
        '[class*="monkeycode"]',

        // === 发现新的固定元素？在这里追加 ===
        // '#evil-popup', '.ad-banner',
    ],

    // ═══════════════════════════════════════════════════════
    // 4. 标签强制拦截 —— 一刀切某些标签类型
    // ═══════════════════════════════════════════════════════
    // 这些标签无论内容是什么，一律拦截
    blockedTags: [
        'iframe',       // 广告/追踪常用
        // 'object',     // 如需拦截 object 标签，取消注释
        // 'embed',      // 如需拦截 embed 标签，取消注释
    ],

    // ═══════════════════════════════════════════════════════
    // 5. 可信 CDN —— 防止误杀本项目依赖的资源
    // ═══════════════════════════════════════════════════════
    // 这些域名的外部资源不会被拦截
    trustedCdns: [
        'cdn.jsdelivr.net',
        'cdnjs.cloudflare.com',
        'unpkg.com',
        'fonts.googleapis.com',
        'fonts.gstatic.com',
    ],

    // ═══════════════════════════════════════════════════════
    // 6. 隐藏样式 —— 被拦截元素的最终归宿
    // ═══════════════════════════════════════════════════════
    // 所有被拦截的元素会被强制应用这些样式
    // !important 确保最高优先级，覆盖注入脚本的任何样式
    hideStyles: {
        'display': 'none !important',
        'visibility': 'hidden !important',
        'opacity': '0 !important',
        'height': '0 !important',
        'width': '0 !important',
        'overflow': 'hidden !important',
        'pointer-events': 'none !important',
        'position': 'absolute !important',
        'z-index': '-9999 !important',
    },

    // ═══════════════════════════════════════════════════════
    // 7. 调试模式 —— 开发时打开，上线时关闭
    // ═══════════════════════════════════════════════════════
    // true = 控制台会打印拦截日志，方便排查
    // false = 静默运行（推荐上线使用）
    debug: false,
};
```

## 二、如何"完全禁止显示"

脚本采用 **5 层拦截**，层层兜底，确保注入内容**绝对不可见**：

| 层级 | 机制 | 作用 |
|------|------|------|
| **Layer 1** | CSS 强制隐藏 | 注入 `<style>` 规则，用 `!important` 覆盖任何样式，让命中元素**立即不可见** |
| **Layer 2** | 原生 API 重写 | 重写 `createElement`、`appendChild`、`insertBefore`、`replaceChild`、`innerHTML`，在**插入源头拦截** |
| **Layer 3** | MutationObserver | 持续监控 DOM 变化，发现新增即移除 |
| **Layer 4** | Shadow DOM 防护 | 对 `attachShadow` 也启动 Observer，防止通过 Shadow Root 绕过 |
| **Layer 5** | 定时清理 | 多阶段定时器（50ms ~ 20s）持续扫描，覆盖各种异步注入时机 |

### "完全禁止"的技术原理

1. **CSS 层**：即使注入脚本成功把元素插进 DOM，`display: none !important` 会让它**瞬间消失**，用户肉眼看不到任何闪烁
2. **API 层**：如果注入脚本尝试 `document.createElement('div')` 创建广告，`appendChild` 会被拦截，**元素根本进不了 DOM**
3. **Observer 层**：如果注入脚本绕过了 API hook（比如用 `document.write`），MutationObserver 会在**下一帧**发现并移除
4. **Shadow DOM 层**：如果注入脚本创建 Shadow Root 并在里面插入广告，Shadow Root 内的 Observer 同样会拦截
5. **定时层**：即使以上全部失效，每 2 秒扫描一次，**60 秒内必定清理**

### 验证拦截效果

在浏览器控制台执行：

```js
// 1. 查看配置
window.__antiInject.config

// 2. 测试某个元素是否会被拦截
var test = document.createElement('div');
test.id = 'mcai-inject-bubble';
window.__antiInject.isBlocked(test);  // → true

// 3. 手动触发清理
window.__antiInject.clean();

// 4. 开启调试模式（临时）
window.__antiInject.config.debug = true;
window.__antiInject.log('测试日志');
```

## 三、发现新注入后的操作流程

1. 打开浏览器开发者工具 → Elements，找到被注入的元素
2. 记录它的 **id**、**class**、**data-属性**、或 **src/href 域名**
3. 打开 `index.html`，在 `CONFIG` 的对应数组中追加
4. 保存，重新部署
5. 刷新页面验证

### 快速判断填哪个数组

| 注入特征 | 填哪里 |
|---------|--------|
| 元素 id/class/name 包含特定词 | `keywords` |
| 外部脚本/图片的域名 | `domains` |
| 已知固定 id 的弹窗/气泡 | `selectors` |
| 某种标签类型一律不要（如 iframe） | `blockedTags` |
