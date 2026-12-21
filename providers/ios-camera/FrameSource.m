#import "FrameSource.h"
#import <fcntl.h>
#import <sys/stat.h>
#import <unistd.h>

static int openRegular(NSString *path, struct stat *info) {
    int fd = open(path.fileSystemRepresentation, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    if (fd >= 0 && (fstat(fd, info) != 0 || !S_ISREG(info->st_mode))) {
        close(fd);
        return -1;
    }
    return fd;
}

static BOOL sameFile(struct stat left, struct stat right) {
    return left.st_dev == right.st_dev && left.st_ino == right.st_ino &&
        left.st_mtimespec.tv_sec == right.st_mtimespec.tv_sec &&
        left.st_mtimespec.tv_nsec == right.st_mtimespec.tv_nsec;
}

@implementation ALFrameSource {
    NSString *_markerPath, *_livePath, *_replayPath;
    BOOL _audio;
    struct stat _marker, _lastFile;
    BOOL _playing, _live, _haveFile, _canRewind;
    off_t _offset;
    NSTimeInterval _lastFrameTime;
}

- (instancetype)initWithDocuments:(NSString *)directory audio:(BOOL)audio {
    if ((self = [super init])) {
        _audio = audio;
        _markerPath = [directory stringByAppendingPathComponent:audio ? @"apploop-audio.play" : @"apploop-camera.play"];
        _livePath = [directory stringByAppendingPathComponent:audio ? @"apploop-live.pcm" : @"apploop-live.bgra"];
        _replayPath = [directory stringByAppendingPathComponent:@"apploop-camera.bgra"];
        _state = @"waiting_for_play";
    }
    return self;
}

- (NSData *)nextFrame {
    _canRewind = NO;
    _error = nil;
    struct stat marker;
    int markerFD = openRegular(_markerPath, &marker);
    if (markerFD < 0) {
        _playing = NO;
        _state = @"waiting_for_play";
        return nil;
    }

    NSTimeInterval now = NSProcessInfo.processInfo.systemUptime;
    if (!_playing || !sameFile(marker, _marker)) {
        char mode[5];
        ssize_t count = read(markerFD, mode, sizeof(mode));
        _live = _audio || (count == 4 && memcmp(mode, "live", 4) == 0) ||
                (count == 5 && memcmp(mode, "live\n", 5) == 0 && marker.st_size == 5);
        _marker = marker;
        _playing = YES;
        _haveFile = NO;
        _offset = 0;
        _lastFrameTime = now;
    }
    close(markerFD);

    struct stat file;
    int fd = openRegular(_live ? _livePath : _replayPath, &file);
    if (fd < 0) {
        _state = @"waiting_for_frames";
        if (!_live || now - _lastFrameTime >= 2.0) {
            _error = _live ? @"stream_stalled" : @"replay_missing";
        }
        return nil;
    }

    NSData *frame = nil;
    BOOL validLength = _audio ? file.st_size % 2 == 0 && file.st_size <= 32000
                             : file.st_size % ALFrameBytes == 0 && (!_live || file.st_size == ALFrameBytes);
    if (file.st_size <= 0 || !validLength) {
        _state = @"invalid_frames";
        _error = _audio ? @"invalid_pcm_length" : @"invalid_frame_length";
    } else if (_live && _haveFile && sameFile(file, _lastFile)) {
        _state = @"live";
        if (now - _lastFrameTime >= 2.0) {
            _error = @"stream_stalled";
        }
    } else {
        if (_haveFile && !sameFile(file, _lastFile)) {
            _offset = 0;
        }
        if (!_live && _offset >= file.st_size) {
            _state = @"replay_complete";
        } else {
            size_t frameSize = _audio ? (size_t)file.st_size : ALFrameBytes;
            NSMutableData *bytes = [NSMutableData dataWithLength:frameSize];
            ssize_t count = pread(fd, bytes.mutableBytes, frameSize, _live ? 0 : _offset);
            if (count >= 0 && (size_t)count == frameSize) {
                _state = _live ? @"live" : @"replaying";
                _lastFrameTime = now;
                _lastFile = file;
                _haveFile = YES;
                _canRewind = YES;
                if (!_live) {
                    _offset += ALFrameBytes;
                }
                frame = bytes;
            } else {
                _state = @"invalid_frames";
                _error = @"frame_read_failed";
            }
        }
    }
    close(fd);
    return frame;
}

- (void)rewindFrame {
    if (_canRewind) {
        if (_live) {
            _haveFile = NO;
        } else {
            _offset -= ALFrameBytes;
        }
        _canRewind = NO;
    }
}

@end
