#import <AppKit/AppKit.h>
#import <objc/runtime.h>

// The CI observer records normal AppKit draws. It never requests a draw.
static NSWindow *observed;
static unsigned draws;
static BOOL hiddenAtCreation;
static BOOL visibleWhenKey;
static BOOL keyObserved;
static id keyObserver;
static void (*originalDraw)(NSView *, SEL, NSRect);
static void recordDraw(NSView *view, SEL command, NSRect rect) {
    originalDraw(view, command, rect);
    if (observed && view.window == observed) draws++;
}
int watchShowWindow(NSWindow *window) {
    if (![NSThread isMainThread] || !window) return 0;
    Class tao = NSClassFromString(@"TaoView");
    if (!tao || ![window.contentView isKindOfClass:tao]) return 0;
    if (!originalDraw) {
        Method method = class_getInstanceMethod(tao, @selector(drawRect:));
        if (!method) return 0;
        originalDraw = (void *)method_setImplementation(method, (IMP)recordDraw);
    }
    if (keyObserver) [[NSNotificationCenter defaultCenter] removeObserver:keyObserver];
    observed = window;
    draws = 0;
    hiddenAtCreation = !window.visible && ![window isKeyWindow];
    visibleWhenKey = NO;
    keyObserved = NO;
    keyObserver = [[NSNotificationCenter defaultCenter] addObserverForName:NSWindowDidBecomeKeyNotification object:window queue:nil usingBlock:^(NSNotification *_) {
        keyObserved = YES;
        visibleWhenKey = window.visible;
    }];
    return hiddenAtCreation;
}
int readShowWindow(NSWindow *window, unsigned *drawCount, unsigned *buttonCount) {
    if (![NSThread isMainThread] || !window || observed != window) return 0;
    *drawCount = draws;
    *buttonCount = 0;
    for (NSTitlebarAccessoryViewController *controller in window.titlebarAccessoryViewControllers) {
        if (![controller.view isKindOfClass:NSClassFromString(@"AvibeShowShareTitleBarHost")]) continue;
        for (NSView *view in controller.view.subviews) {
            if ([view isKindOfClass:NSClassFromString(@"AvibeShowTitleBarButton")]) (*buttonCount)++;
        }
    }
    return hiddenAtCreation && keyObserved && visibleWhenKey && window.visible && [window isKeyWindow];
}
