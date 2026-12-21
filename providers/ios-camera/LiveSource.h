#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

typedef struct {
    uint64_t connection;
    NSUInteger received;
    NSUInteger delivered;
    NSUInteger dropped;
    NSUInteger queueDropped;
    NSUInteger disconnectDropped;
    NSUInteger deliveryDropped;
} ALLiveCounts;

@interface ALLiveSource : NSObject
- (instancetype)initWithPort:(nullable NSString *)port token:(nullable NSString *)token;
// Coalesce wakeups when the delegate is busy. The frame queue remains bounded.
- (void)setWakeup:(dispatch_source_t)source forAudio:(BOOL)audio;
- (nullable NSData *)takeFrameForAudio:(BOOL)audio generation:(NSUInteger *)generation;
- (BOOL)isCurrentGeneration:(NSUInteger)generation;
- (void)recordDeliveryForAudio:(BOOL)audio generation:(NSUInteger)generation sent:(BOOL)sent;
- (NSString *)stateForAudio:(BOOL)audio counts:(ALLiveCounts *)counts error:(NSString *_Nullable *_Nonnull)error;
@end

NS_ASSUME_NONNULL_END
