#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

enum { ALFrameWidth = 640, ALFrameHeight = 480, ALFrameBytes = ALFrameWidth * ALFrameHeight * 4 };

@interface ALFrameSource : NSObject
- (instancetype)initWithDocuments:(NSString *)directory audio:(BOOL)audio;
@property(nonatomic, readonly) NSString *state;
@property(nonatomic, readonly, nullable) NSString *error;
- (nullable NSData *)nextFrame;
- (void)rewindFrame;
@end

NS_ASSUME_NONNULL_END
