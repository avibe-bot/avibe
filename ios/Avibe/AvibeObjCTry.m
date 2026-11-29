#import "AvibeObjCTry.h"

NSException *_Nullable AvibeObjCTry(NS_NOESCAPE void (^block)(void)) {
    @try {
        block();
    } @catch (NSException *exception) {
        return exception;
    }
    return nil;
}
