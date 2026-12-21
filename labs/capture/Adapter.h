#import <AVFoundation/AVFoundation.h>

typedef struct {
    uint64_t sequence;
    int64_t timestampNanoseconds;
    size_t width;
    size_t height;
    size_t rowBytes;
    const uint8_t *bytes;
    size_t byteCount;
} ALFrame; // BGRA, top-left origin, no mirroring.

typedef struct {
    const char *deliveryLayer;
    BOOL subscribed;
    BOOL running;
    uint64_t delivered;
} ALInputStatus;

@interface ALCaptureAdapter : NSObject
- (ALInputStatus)prepare:(AVCaptureVideoDataOutput *)output;
- (ALInputStatus)start;
- (ALInputStatus)stop;
- (BOOL)deliverFrame:(ALFrame)frame;
@end

// Probe integration entry point, tightly packed BGRA, borrowed until return.
void ALDeliver(const unsigned char *bgra, int width, int height);
