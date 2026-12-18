#import <AVFoundation/AVFoundation.h>
#import <AudioToolbox/AudioToolbox.h>
#import <CoreAudio/CoreAudio.h>
#import <Foundation/Foundation.h>
#import <math.h>
#import <stdatomic.h>
#import <stdbool.h>
#import <stdint.h>
#import <stdlib.h>
#import <string.h>
#import <time.h>

typedef void (*AvibeVoicePermissionFn)(void *ctx, bool granted);
typedef void (*AvibeVoiceDeviceFn)(void *ctx, const char *uid, const char *name);
typedef void (*AvibeVoiceLiveFn)(void *ctx, uint32_t first_buffer_ms, uint32_t engine_ms, bool device_fallback);
typedef void (*AvibeVoicePcmFn)(void *ctx, const uint8_t *bytes, size_t len);
typedef void (*AvibeVoiceEndedFn)(void *ctx, const char *reason);
typedef void (*AvibeVoiceReleaseFn)(void *ctx);

static const double kAvibeTargetSampleRate = 16000.0;
static const NSUInteger kAvibeChunkBytes = 3200; // 100 ms of 16 kHz mono Int16LE (1600 samples * 2 bytes)
static const uint32_t kAvibeMaxConfigRestarts = 4;

static dispatch_queue_t avibe_voice_capture_queue(void) {
    static dispatch_queue_t queue = nil;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        queue = dispatch_queue_create("com.avibe.desktop.voice-capture", DISPATCH_QUEUE_SERIAL);
    });
    return queue;
}

static uint64_t avibe_monotonic_ns(void) {
    return clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
}

static uint32_t avibe_elapsed_ms(uint64_t start_ns) {
    uint64_t now_ns = avibe_monotonic_ns();
    if (now_ns <= start_ns) {
        return 0;
    }
    uint64_t ms = (now_ns - start_ns) / 1000000ULL;
    return ms > UINT32_MAX ? UINT32_MAX : (uint32_t)ms;
}

static bool avibe_device_has_input_channels(AudioDeviceID device_id) {
    AudioObjectPropertyAddress addr = {
        kAudioDevicePropertyStreamConfiguration,
        kAudioDevicePropertyScopeInput,
        kAudioObjectPropertyElementMain
    };
    UInt32 data_size = 0;
    OSStatus status = AudioObjectGetPropertyDataSize(device_id, &addr, 0, NULL, &data_size);
    if (status != noErr || data_size == 0) {
        return false;
    }
    AudioBufferList *buffer_list = (AudioBufferList *)malloc(data_size);
    if (buffer_list == NULL) {
        return false;
    }
    status = AudioObjectGetPropertyData(device_id, &addr, 0, NULL, &data_size, buffer_list);
    UInt32 total_channels = 0;
    if (status == noErr) {
        for (UInt32 i = 0; i < buffer_list->mNumberBuffers; i++) {
            total_channels += buffer_list->mBuffers[i].mNumberChannels;
        }
    }
    free(buffer_list);
    return status == noErr && total_channels > 0;
}

static NSString *avibe_copy_device_string(AudioDeviceID device_id, AudioObjectPropertySelector selector) {
    AudioObjectPropertyAddress addr = {
        selector,
        kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain
    };
    CFStringRef value = NULL;
    UInt32 data_size = sizeof(CFStringRef);
    OSStatus status = AudioObjectGetPropertyData(device_id, &addr, 0, NULL, &data_size, &value);
    if (status != noErr || value == NULL) {
        return nil;
    }
    return CFBridgingRelease(value);
}

static bool avibe_translate_uid_to_input_device(NSString *uid, AudioDeviceID *device_out) {
    if (uid == nil || uid.length == 0 || device_out == NULL) {
        return false;
    }
    AudioObjectPropertyAddress addr = {
        kAudioHardwarePropertyTranslateUIDToDevice,
        kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain
    };
    CFStringRef cf_uid = (__bridge CFStringRef)uid;
    AudioDeviceID device_id = kAudioObjectUnknown;
    AudioValueTranslation translation = {
        .mInputData = &cf_uid,
        .mInputDataSize = sizeof(CFStringRef),
        .mOutputData = &device_id,
        .mOutputDataSize = sizeof(AudioDeviceID)
    };
    UInt32 data_size = sizeof(AudioValueTranslation);
    OSStatus status = AudioObjectGetPropertyData(
        kAudioObjectSystemObject,
        &addr,
        0,
        NULL,
        &data_size,
        &translation
    );
    if (status != noErr || device_id == kAudioObjectUnknown) {
        return false;
    }
    if (!avibe_device_has_input_channels(device_id)) {
        return false;
    }
    *device_out = device_id;
    return true;
}

static AVAudioPCMBuffer *avibe_copy_pcm_buffer(AVAudioPCMBuffer *source) {
    if (source == nil || source.frameLength == 0 || source.format == nil) {
        return nil;
    }
    AVAudioPCMBuffer *copy = [[AVAudioPCMBuffer alloc] initWithPCMFormat:source.format frameCapacity:source.frameLength];
    if (copy == nil) {
        return nil;
    }
    copy.frameLength = source.frameLength;
    const AudioBufferList *src_list = source.audioBufferList;
    AudioBufferList *dst_list = copy.mutableAudioBufferList;
    if (src_list == NULL || dst_list == NULL || src_list->mNumberBuffers != dst_list->mNumberBuffers) {
        return nil;
    }
    for (UInt32 i = 0; i < src_list->mNumberBuffers; i++) {
        const AudioBuffer *src_buf = &src_list->mBuffers[i];
        AudioBuffer *dst_buf = &dst_list->mBuffers[i];
        if (src_buf->mData == NULL || dst_buf->mData == NULL) {
            return nil;
        }
        UInt32 copy_bytes = src_buf->mDataByteSize < dst_buf->mDataByteSize
            ? src_buf->mDataByteSize
            : dst_buf->mDataByteSize;
        memcpy(dst_buf->mData, src_buf->mData, copy_bytes);
        dst_buf->mDataByteSize = copy_bytes;
    }
    return copy;
}

@interface AvibeVoiceCaptureSession : NSObject {
@public
    dispatch_queue_t _queue;
    atomic_bool _stopRequested;
    atomic_bool _discardQueued;
    NSString *_deviceUid;
    void *_ctx;
    AvibeVoiceLiveFn _onLive;
    AvibeVoicePcmFn _onPcm;
    AvibeVoiceEndedFn _onEnded;
    AvibeVoiceReleaseFn _onRelease;

    AVAudioEngine *_engine;
    AVAudioFormat *_targetFormat;
    AVAudioConverter *_converter;
    id<NSObject> _configObserver;
    NSMutableData *_pcmAccum;

    uint64_t _startTimeNs;
    uint32_t _engineStartMs;
    uint32_t _restarts;
    uint64_t _tapGeneration;
    bool _deviceFallback;
    bool _liveFired;
    bool _finished;
}
@end

@implementation AvibeVoiceCaptureSession

- (instancetype)initWithDeviceUid:(NSString *)deviceUid
                              ctx:(void *)ctx
                           onLive:(AvibeVoiceLiveFn)onLive
                            onPcm:(AvibeVoicePcmFn)onPcm
                          onEnded:(AvibeVoiceEndedFn)onEnded
                        onRelease:(AvibeVoiceReleaseFn)onRelease {
    self = [super init];
    if (self != nil) {
        _queue = avibe_voice_capture_queue();
        atomic_init(&_stopRequested, false);
        atomic_init(&_discardQueued, false);
        _deviceUid = [deviceUid copy];
        _ctx = ctx;
        _onLive = onLive;
        _onPcm = onPcm;
        _onEnded = onEnded;
        _onRelease = onRelease;
        _targetFormat = [[AVAudioFormat alloc] initWithCommonFormat:AVAudioPCMFormatInt16
                                                         sampleRate:kAvibeTargetSampleRate
                                                           channels:1
                                                        interleaved:YES];
        _pcmAccum = [[NSMutableData alloc] initWithCapacity:kAvibeChunkBytes * 2];
        _startTimeNs = avibe_monotonic_ns();
    }
    return self;
}

- (void)removeEngineOnQueue {
    if (_configObserver != nil) {
        [[NSNotificationCenter defaultCenter] removeObserver:_configObserver];
        _configObserver = nil;
    }
    if (_engine != nil) {
        @try {
            [[_engine inputNode] removeTapOnBus:0];
        } @catch (NSException *exception) {
            (void)exception;
        }
        @try {
            [_engine stop];
        } @catch (NSException *exception) {
            (void)exception;
        }
        _engine = nil;
    }
    _converter = nil;
}

- (void)drainConverterTailOnQueue {
    if (_converter == nil || _targetFormat == nil) {
        return;
    }
    AVAudioPCMBuffer *outBuffer = [[AVAudioPCMBuffer alloc] initWithPCMFormat:_targetFormat frameCapacity:2048];
    if (outBuffer == nil) {
        return;
    }
    NSError *convertError = nil;
    AVAudioConverterOutputStatus status = [_converter convertToBuffer:outBuffer
                                                                error:&convertError
                                                   withInputFromBlock:^AVAudioBuffer *(
                                                       AVAudioPacketCount inNumberOfPackets,
                                                       AVAudioConverterInputStatus *outStatus
                                                   ) {
        (void)inNumberOfPackets;
        *outStatus = AVAudioConverterInputStatus_EndOfStream;
        return nil;
    }];
    if (status == AVAudioConverterOutputStatus_Error || outBuffer.frameLength == 0) {
        return;
    }
    if (outBuffer.int16ChannelData == NULL || outBuffer.int16ChannelData[0] == NULL) {
        return;
    }
    size_t convertedBytes = (size_t)outBuffer.frameLength * sizeof(int16_t);
    if (convertedBytes > 0) {
        [_pcmAccum appendBytes:outBuffer.int16ChannelData[0] length:convertedBytes];
    }
}

- (void)finishOnQueueWithReason:(const char *)reason flushTail:(bool)flushTail {
    if (_finished) {
        return;
    }
    _finished = true;
    atomic_store(&_stopRequested, true);
    atomic_store(&_discardQueued, true);
    _tapGeneration += 1;

    if (flushTail && _liveFired) {
        [self drainConverterTailOnQueue];
    }

    [self removeEngineOnQueue];

    if (flushTail && _liveFired && _onPcm != NULL) {
        while (_pcmAccum.length > 0) {
            NSUInteger chunkLen = _pcmAccum.length >= kAvibeChunkBytes ? kAvibeChunkBytes : _pcmAccum.length;
            _onPcm(_ctx, (const uint8_t *)_pcmAccum.bytes, chunkLen);
            [_pcmAccum replaceBytesInRange:NSMakeRange(0, chunkLen) withBytes:NULL length:0];
        }
    }
    [_pcmAccum setLength:0];

    AvibeVoiceEndedFn onEnded = _onEnded;
    AvibeVoiceReleaseFn onRelease = _onRelease;
    void *ctx = _ctx;

    _ctx = NULL;
    _onLive = NULL;
    _onPcm = NULL;
    _onEnded = NULL;
    _onRelease = NULL;

    if (onEnded != NULL) {
        onEnded(ctx, reason);
    }
    if (onRelease != NULL) {
        onRelease(ctx);
    }
}

- (bool)configureAndStartEngineOnQueue:(bool)isRestart failureReason:(const char **)failureReasonOut {
    if (failureReasonOut != NULL) {
        *failureReasonOut = "failed";
    }
    if (_finished || atomic_load(&_stopRequested) || _targetFormat == nil) {
        return false;
    }
    @try {
        AVAudioEngine *engine = [[AVAudioEngine alloc] init];
        _engine = engine;
        AVAudioInputNode *inputNode = [engine inputNode];
        if (inputNode == nil) {
            if (failureReasonOut != NULL) {
                *failureReasonOut = "no_device";
            }
            [self removeEngineOnQueue];
            return false;
        }

        if (_deviceUid != nil && _deviceUid.length > 0) {
            AudioDeviceID deviceId = kAudioObjectUnknown;
            if (avibe_translate_uid_to_input_device(_deviceUid, &deviceId)) {
                AudioUnit inputUnit = [inputNode audioUnit];
                if (inputUnit != NULL) {
                    OSStatus setStatus = AudioUnitSetProperty(
                        inputUnit,
                        kAudioOutputUnitProperty_CurrentDevice,
                        kAudioUnitScope_Global,
                        0,
                        &deviceId,
                        sizeof(deviceId)
                    );
                    if (setStatus != noErr) {
                        _deviceFallback = true;
                    }
                } else {
                    _deviceFallback = true;
                }
            } else {
                _deviceFallback = true;
            }
        }

        AVAudioFormat *inputFormat = [inputNode inputFormatForBus:0];
        if (inputFormat == nil || inputFormat.sampleRate <= 0.0 || inputFormat.channelCount == 0) {
            if (failureReasonOut != NULL) {
                *failureReasonOut = "no_device";
            }
            [self removeEngineOnQueue];
            return false;
        }

        AVAudioConverter *converter = [[AVAudioConverter alloc] initFromFormat:inputFormat toFormat:_targetFormat];
        if (converter == nil) {
            [self removeEngineOnQueue];
            return false;
        }
        if (inputFormat.channelCount > 2) {
            converter.channelMap = @[@0];
        }
        _converter = converter;

        _tapGeneration += 1;
        uint64_t expectedGeneration = _tapGeneration;
        __weak AvibeVoiceCaptureSession *weakSelf = self;

        [inputNode installTapOnBus:0
                        bufferSize:1024
                            format:inputFormat
                             block:^(AVAudioPCMBuffer *buffer, AVAudioTime *when) {
            (void)when;
            AvibeVoiceCaptureSession *strongSelf = weakSelf;
            if (strongSelf == nil || atomic_load(&strongSelf->_stopRequested)) {
                return;
            }
            AVAudioPCMBuffer *copy = avibe_copy_pcm_buffer(buffer);
            if (copy == nil) {
                return;
            }
            dispatch_async(strongSelf->_queue, ^{
                [strongSelf processBufferOnQueue:copy generation:expectedGeneration];
            });
        }];

        uint64_t engineStartNs = avibe_monotonic_ns();
        [engine prepare];
        NSError *startError = nil;
        BOOL started = [engine startAndReturnError:&startError];
        if (!started) {
            [self removeEngineOnQueue];
            return false;
        }

        if (!isRestart) {
            _engineStartMs = avibe_elapsed_ms(engineStartNs);
        }

        // Register configuration-change observer only after start succeeds so
        // selecting a non-default input device during setup cannot self-trigger
        // a restart loop.
        _configObserver = [[NSNotificationCenter defaultCenter]
            addObserverForName:AVAudioEngineConfigurationChangeNotification
                        object:engine
                         queue:nil
                    usingBlock:^(NSNotification *note) {
            (void)note;
            AvibeVoiceCaptureSession *strongSelf = weakSelf;
            if (strongSelf == nil || atomic_load(&strongSelf->_stopRequested)) {
                return;
            }
            dispatch_async(strongSelf->_queue, ^{
                [strongSelf handleConfigChangeOnQueue:engine];
            });
        }];
        return true;
    } @catch (NSException *exception) {
        (void)exception;
        [self removeEngineOnQueue];
        return false;
    }
}

- (void)startOnQueue {
    if (_finished || atomic_load(&_stopRequested)) {
        [self finishOnQueueWithReason:NULL flushTail:false];
        return;
    }
    const char *failureReason = "failed";
    if (![self configureAndStartEngineOnQueue:false failureReason:&failureReason]) {
        [self finishOnQueueWithReason:failureReason flushTail:false];
    }
}

- (void)handleConfigChangeOnQueue:(AVAudioEngine *)changedEngine {
    if (_finished || atomic_load(&_stopRequested) || _engine != changedEngine) {
        return;
    }
    // On a genuine hardware route/format change, AVAudioEngine stops itself
    // before posting AVAudioEngineConfigurationChangeNotification.
    if (changedEngine.isRunning) {
        return;
    }
    if (_restarts >= kAvibeMaxConfigRestarts) {
        [self finishOnQueueWithReason:"route" flushTail:false];
        return;
    }
    _restarts += 1;
    [self removeEngineOnQueue];
    if (![self configureAndStartEngineOnQueue:true failureReason:NULL]) {
        [self finishOnQueueWithReason:"route" flushTail:false];
    }
}

- (void)processBufferOnQueue:(AVAudioPCMBuffer *)inputBuffer generation:(uint64_t)generation {
    if (_finished || atomic_load(&_discardQueued) || generation != _tapGeneration) {
        return;
    }
    if (_converter == nil || _targetFormat == nil || inputBuffer.frameLength == 0) {
        return;
    }

    double ratio = kAvibeTargetSampleRate / inputBuffer.format.sampleRate;
    AVAudioFrameCount outCapacity = (AVAudioFrameCount)ceil((double)inputBuffer.frameLength * ratio) + 64;
    if (outCapacity < 64) {
        outCapacity = 64;
    }

    AVAudioPCMBuffer *outBuffer = [[AVAudioPCMBuffer alloc] initWithPCMFormat:_targetFormat frameCapacity:outCapacity];
    if (outBuffer == nil) {
        return;
    }

    __block bool provided = false;
    NSError *convertError = nil;
    AVAudioConverterOutputStatus status = [_converter convertToBuffer:outBuffer
                                                                error:&convertError
                                                   withInputFromBlock:^AVAudioBuffer *(
                                                       AVAudioPacketCount inNumberOfPackets,
                                                       AVAudioConverterInputStatus *outStatus
                                                   ) {
        (void)inNumberOfPackets;
        if (provided) {
            *outStatus = AVAudioConverterInputStatus_NoDataNow;
            return nil;
        }
        provided = true;
        *outStatus = AVAudioConverterInputStatus_HaveData;
        return inputBuffer;
    }];

    if (status == AVAudioConverterOutputStatus_Error || outBuffer.frameLength == 0) {
        return;
    }
    if (outBuffer.int16ChannelData == NULL || outBuffer.int16ChannelData[0] == NULL) {
        return;
    }

    size_t convertedBytes = (size_t)outBuffer.frameLength * sizeof(int16_t);
    if (convertedBytes == 0) {
        return;
    }

    [_pcmAccum appendBytes:outBuffer.int16ChannelData[0] length:convertedBytes];

    if (!_liveFired) {
        _liveFired = true;
        uint32_t firstBufferMs = avibe_elapsed_ms(_startTimeNs);
        if (_onLive != NULL) {
            _onLive(_ctx, firstBufferMs, _engineStartMs, _deviceFallback);
        }
    }

    while (!_finished && _pcmAccum.length >= kAvibeChunkBytes) {
        if (_onPcm != NULL) {
            _onPcm(_ctx, (const uint8_t *)_pcmAccum.bytes, kAvibeChunkBytes);
        }
        [_pcmAccum replaceBytesInRange:NSMakeRange(0, kAvibeChunkBytes) withBytes:NULL length:0];
    }
}

@end

int32_t avibe_macos_voice_permission_status(void) {
    @autoreleasepool {
        AVAuthorizationStatus status = [AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeAudio];
        switch (status) {
            case AVAuthorizationStatusNotDetermined:
                return 0;
            case AVAuthorizationStatusRestricted:
                return 1;
            case AVAuthorizationStatusDenied:
                return 2;
            case AVAuthorizationStatusAuthorized:
                return 3;
        }
        return -1;
    }
}

void avibe_macos_voice_request_permission(void *ctx, AvibeVoicePermissionFn cb) {
    if (cb == NULL) {
        return;
    }
    @autoreleasepool {
        [AVCaptureDevice requestAccessForMediaType:AVMediaTypeAudio completionHandler:^(BOOL granted) {
            @autoreleasepool {
                cb(ctx, granted ? true : false);
            }
        }];
    }
}

void avibe_macos_voice_list_input_devices(void *ctx, AvibeVoiceDeviceFn cb) {
    if (cb == NULL) {
        return;
    }
    @autoreleasepool {
        AudioObjectPropertyAddress addr = {
            kAudioHardwarePropertyDevices,
            kAudioObjectPropertyScopeGlobal,
            kAudioObjectPropertyElementMain
        };
        UInt32 data_size = 0;
        OSStatus status = AudioObjectGetPropertyDataSize(kAudioObjectSystemObject, &addr, 0, NULL, &data_size);
        if (status != noErr || data_size == 0) {
            return;
        }
        UInt32 count = data_size / sizeof(AudioDeviceID);
        if (count == 0) {
            return;
        }
        AudioDeviceID *devices = (AudioDeviceID *)malloc(data_size);
        if (devices == NULL) {
            return;
        }
        status = AudioObjectGetPropertyData(kAudioObjectSystemObject, &addr, 0, NULL, &data_size, devices);
        if (status == noErr) {
            UInt32 actual_count = data_size / sizeof(AudioDeviceID);
            for (UInt32 i = 0; i < actual_count; i++) {
                AudioDeviceID device_id = devices[i];
                if (!avibe_device_has_input_channels(device_id)) {
                    continue;
                }
                NSString *uid = avibe_copy_device_string(device_id, kAudioDevicePropertyDeviceUID);
                NSString *name = avibe_copy_device_string(device_id, kAudioObjectPropertyName);
                const char *uid_utf8 = uid != nil ? uid.UTF8String : NULL;
                const char *name_utf8 = name != nil ? name.UTF8String : NULL;
                if (uid_utf8 != NULL && uid_utf8[0] != '\0' && name_utf8 != NULL && name_utf8[0] != '\0') {
                    cb(ctx, uid_utf8, name_utf8);
                }
            }
        }
        free(devices);
    }
}

int32_t avibe_macos_voice_start(
    void **handle_out,
    const char *device_uid,
    void *ctx,
    AvibeVoiceLiveFn on_live,
    AvibeVoicePcmFn on_pcm,
    AvibeVoiceEndedFn on_ended,
    AvibeVoiceReleaseFn on_release
) {
    if (handle_out != NULL) {
        *handle_out = NULL;
    }
    if (handle_out == NULL || on_live == NULL || on_pcm == NULL || on_ended == NULL || on_release == NULL) {
        return 2;
    }
    @autoreleasepool {
        if (avibe_macos_voice_permission_status() != 3) {
            return 1;
        }
        NSString *uid = nil;
        if (device_uid != NULL && device_uid[0] != '\0') {
            uid = [NSString stringWithUTF8String:device_uid];
        }
        AvibeVoiceCaptureSession *session = [[AvibeVoiceCaptureSession alloc] initWithDeviceUid:uid
                                                                                            ctx:ctx
                                                                                         onLive:on_live
                                                                                          onPcm:on_pcm
                                                                                        onEnded:on_ended
                                                                                      onRelease:on_release];
        if (session == nil) {
            return 2;
        }
        *handle_out = (void *)CFBridgingRetain(session);
        dispatch_async(session->_queue, ^{
            [session startOnQueue];
        });
        return 0;
    }
}

void avibe_macos_voice_stop(void *handle, bool flush_tail) {
    if (handle == NULL) {
        return;
    }
    @autoreleasepool {
        AvibeVoiceCaptureSession *session = CFBridgingRelease(handle);
        atomic_store(&session->_stopRequested, true);
        atomic_store(&session->_discardQueued, !flush_tail);
        dispatch_async(session->_queue, ^{
            [session finishOnQueueWithReason:NULL flushTail:flush_tail];
        });
    }
}
