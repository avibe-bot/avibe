#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

/// Runs `block` and returns the Objective-C exception it raised, or nil.
/// Swift cannot catch an `NSException`: an API that raises one (AVFAudio's
/// `installTap` on a format the hardware does not have) would end the App.
FOUNDATION_EXPORT NSException *_Nullable AvibeObjCTry(NS_NOESCAPE void (^block)(void));

NS_ASSUME_NONNULL_END
