#import <UIKit/UIKit.h>

NSData *AppLoopWindowJPEG(UIWindow *window, NSArray<NSValue *> *redactions, BOOL afterScreenUpdates);
NSData *AppLoopInspectWindow(UIWindow *window);
NSString *AppLoopPerformCoordinateAction(UIWindow *window, NSString *action, NSDictionary *request);
