#import <AVFoundation/AVFoundation.h>

void ALInstallPreviewLayers(void);
// Call before exposing any virtual inputs on this session.
void ALPreparePreviewSessionForVirtualInput(AVCaptureSession *session);
// The replay queue may query subscriptions without waiting for the main thread.
BOOL ALHasPreviewLayer(AVCaptureSession *session);
// Presents one 640x480 BGRA frame on the main thread.
BOOL ALPresentPreviewFrame(AVCaptureSession *session, NSData *bgra);
