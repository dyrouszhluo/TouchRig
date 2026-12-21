#import <UIKit/UIKit.h>
#import <WebKit/WebKit.h>

// The link lives only in this disposable app's environment and ephemeral web view.
@interface ALPadProbeScene : UIResponder <UIWindowSceneDelegate, WKNavigationDelegate>
@property(nonatomic, strong) UIWindow *window;
@property(nonatomic, strong) WKWebView *browser;
@end

@implementation ALPadProbeScene
- (void)report:(NSString *)state {
    NSString *documents = NSSearchPathForDirectoriesInDomains(NSDocumentDirectory, NSUserDomainMask, YES).firstObject;
    [state writeToFile:[documents stringByAppendingPathComponent:@"pad-check.txt"]
            atomically:YES encoding:NSUTF8StringEncoding error:NULL];
}

- (void)scene:(UIScene *)scene willConnectToSession:(UISceneSession *)session
      options:(UISceneConnectionOptions *)options {
    (void)session;
    (void)options;
    NSString *link = NSProcessInfo.processInfo.environment[@"APPLOOP_TEST_PAD"];
    NSURL *url = [NSURL URLWithString:link];
    if (![url.scheme isEqual:@"http"] || ![url.host isEqual:@"127.0.0.1"] ||
        !url.port || ![url.fragment hasPrefix:@"token="]) {
        [self report:@"invalid-link"];
        return;
    }
    WKWebViewConfiguration *config = [WKWebViewConfiguration new];
    config.websiteDataStore = WKWebsiteDataStore.nonPersistentDataStore;
    self.browser = [[WKWebView alloc] initWithFrame:CGRectZero configuration:config];
    self.browser.navigationDelegate = self;
    self.window = [[UIWindow alloc] initWithWindowScene:(UIWindowScene *)scene];
    self.window.rootViewController = [UIViewController new];
    self.window.rootViewController.view = self.browser;
    [self.window makeKeyAndVisible];
    [self report:@"loading"];
    [self.browser loadRequest:[NSURLRequest requestWithURL:url]];
}

- (void)webView:(WKWebView *)view didFinishNavigation:(WKNavigation *)navigation {
    (void)view;
    (void)navigation;
    NSString *file = [NSBundle.mainBundle pathForResource:@"check" ofType:@"js"];
    NSString *script = [NSString stringWithContentsOfFile:file encoding:NSUTF8StringEncoding error:NULL];
    [self poll:script];
}

- (void)poll:(NSString *)script {
    [self.browser evaluateJavaScript:script completionHandler:^(id value, NSError *error) {
        if (error || ![@[@"waiting", @"sent", @"delivered", @"unpaired", @"layout", @"rejected",
                         @"unsupported", @"pointer-not-found", @"page-error"] containsObject:value]) {
            [self report:@"script-error"];
            return;
        }
        [self report:value];
        if ([value isEqual:@"waiting"] || [value isEqual:@"sent"]) {
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, NSEC_PER_SEC / 4), dispatch_get_main_queue(), ^{
                [self poll:script];
            });
        }
    }];
}
@end

@interface ALPadProbeApp : UIResponder <UIApplicationDelegate>
@end
@implementation ALPadProbeApp
@end

int main(int argc, char **argv) {
    @autoreleasepool {
        return UIApplicationMain(argc, argv, nil, NSStringFromClass(ALPadProbeApp.class));
    }
}
