// Asks the system, from inside the running app, whether a passkey of a domain is at hand here.
#import <AppKit/AppKit.h>
#import <AuthenticationServices/AuthenticationServices.h>
#import <CoreGraphics/CoreGraphics.h>
static void line(NSString *s) { FILE *f = fopen("/tmp/ask.log", "a"); fprintf(f, "%s\n", s.UTF8String); fclose(f); }
static NSSet *windows(void) {
  NSMutableSet *out = [NSMutableSet set];
  NSArray *all = CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID));
  for (NSDictionary *w in all) [out addObject:[NSString stringWithFormat:@"%@#%@ layer %@ %@x%@", w[@"kCGWindowOwnerName"], w[@"kCGWindowNumber"], w[@"kCGWindowLayer"], w[@"kCGWindowBounds"][@"Width"], w[@"kCGWindowBounds"][@"Height"]]];
  return out;
}
@interface Ses9Ask : NSObject <ASAuthorizationControllerDelegate, ASAuthorizationControllerPresentationContextProviding>
@property ASAuthorizationController *controller; @property NSString *name; @property NSDate *start; @property NSSet *before; @property NSMutableSet *seen; @property BOOL over; @property NSArray *rest; @property (copy) void (^answer)(long, NSString *);
@end
static NSMutableArray *keep;
@implementation Ses9Ask
- (NSWindow *)presentationAnchorForAuthorizationController:(ASAuthorizationController *)c { return NSApp.mainWindow ?: NSApp.windows.firstObject; }
- (void)end:(NSString *)what {
  if (self.over) return; self.over = YES; [self look];
  line([NSString stringWithFormat:@"ASKED %@ -> %@ after %.2f s, new windows: %@", self.name, what, -self.start.timeIntervalSinceNow, self.seen.count ? [self.seen.allObjects componentsJoinedByString:@" ; "] : @"none"]);
  dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 2 * NSEC_PER_SEC), dispatch_get_main_queue(), ^{ [Ses9Ask run:self.rest]; });
}
- (void)look { NSMutableSet *now = [windows() mutableCopy]; [now minusSet:self.before]; [self.seen unionSet:now]; }
- (void)tick { if (self.over) return; [self look]; dispatch_after(dispatch_time(DISPATCH_TIME_NOW, NSEC_PER_SEC / 20), dispatch_get_main_queue(), ^{ [self tick]; }); }
- (void)authorizationController:(ASAuthorizationController *)c didCompleteWithAuthorization:(ASAuthorization *)a { [self end:@"AN ASSERTION"]; }
- (void)authorizationController:(ASAuthorizationController *)c didCompleteWithError:(NSError *)e {
  if (self.answer) { self.answer((long)e.code, e.localizedFailureReason ?: e.localizedDescription); self.answer = nil; return; }
  NSMutableString *s = [NSMutableString stringWithFormat:@"%@ %ld \"%@\"", e.domain, (long)e.code, e.localizedFailureReason ?: e.localizedDescription];
  for (NSError *u in e.underlyingErrors) [s appendFormat:@" <- %@ %ld", u.domain, (long)u.code];
  [s appendFormat:@" keys[%@]", [[e.userInfo.allKeys sortedArrayUsingSelector:@selector(compare:)] componentsJoinedByString:@","]];
  [self end:s];
}
+ (void)quiet:(NSString *)domain then:(void (^)(long, NSString *))then {
  Ses9Ask *a = [Ses9Ask new]; [keep addObject:a]; a.answer = then;
  uint8_t random[32]; arc4random_buf(random, 32); NSData *bytes = [NSData dataWithBytes:random length:32];
  ASAuthorizationPlatformPublicKeyCredentialProvider *p = [[ASAuthorizationPlatformPublicKeyCredentialProvider alloc] initWithRelyingPartyIdentifier:domain];
  ASAuthorizationPlatformPublicKeyCredentialAssertionRequest *r = [p createCredentialAssertionRequestWithChallenge:bytes];
  r.allowedCredentials = @[[[ASAuthorizationPlatformPublicKeyCredentialDescriptor alloc] initWithCredentialID:bytes]];
  a.controller = [[ASAuthorizationController alloc] initWithAuthorizationRequests:@[r]]; a.controller.delegate = a; a.controller.presentationContextProvider = a;
  [a.controller performRequestsWithOptions:ASAuthorizationControllerRequestOptionPreferImmediatelyAvailableCredentials];
}
+ (void)run:(NSArray *)cases {
  if (!cases.count) { line(@"ASKED all"); return; }
  NSArray *one = [cases[0] componentsSeparatedByString:@" "];
  if ([one[0] isEqual:@"until"]) {
    static NSDate *first; static int asked; if (!first) { first = [NSDate date]; asked = 0; }
    [Ses9Ask quiet:one[1] then:^(long code, NSString *text) {
      asked++; double t = -first.timeIntervalSinceNow; BOOL end = code == 1001 || t > [one[2] doubleValue];
      if (asked == 1 || end) line([NSString stringWithFormat:@"UNTIL %@: question %d answered %ld after %.1f s since the first \"%@\"", one[1], asked, code, t, text]);
      if (end) first = nil;
      NSArray *next = end ? [cases subarrayWithRange:NSMakeRange(1, cases.count - 1)] : cases;
      dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 2 * NSEC_PER_SEC), dispatch_get_main_queue(), ^{ [Ses9Ask run:next]; });
    }]; return;
  }
  Ses9Ask *a = [Ses9Ask new]; [keep addObject:a]; a.name = cases[0]; a.rest = [cases subarrayWithRange:NSMakeRange(1, cases.count - 1)]; a.seen = [NSMutableSet set];
  uint8_t random[32]; arc4random_buf(random, 32); NSData *bytes = [NSData dataWithBytes:random length:32];
  ASAuthorizationPlatformPublicKeyCredentialProvider *p = [[ASAuthorizationPlatformPublicKeyCredentialProvider alloc] initWithRelyingPartyIdentifier:one[1]];
  ASAuthorizationPlatformPublicKeyCredentialAssertionRequest *r = [p createCredentialAssertionRequestWithChallenge:bytes];
  r.allowedCredentials = @[[[ASAuthorizationPlatformPublicKeyCredentialDescriptor alloc] initWithCredentialID:bytes]];
  a.controller = [[ASAuthorizationController alloc] initWithAuthorizationRequests:@[r]]; a.controller.delegate = a; a.controller.presentationContextProvider = a;
  a.before = windows(); a.start = [NSDate date]; [a tick];
  if ([one[0] isEqual:@"silent"]) [a.controller performRequestsWithOptions:ASAuthorizationControllerRequestOptionPreferImmediatelyAvailableCredentials]; else [a.controller performRequests];
  dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 8 * NSEC_PER_SEC), dispatch_get_main_queue(), ^{
    if (a.over) return; line([NSString stringWithFormat:@"ASKED %@: no answer in 8 s, ended by us", a.name]); [a.controller cancel];
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 3 * NSEC_PER_SEC), dispatch_get_main_queue(), ^{ [a end:@"NO ANSWER"]; });
  });
}
@end
__attribute__((constructor)) static void begin(void) {
  dispatch_async(dispatch_get_main_queue(), ^{
    keep = [NSMutableArray array]; line([NSString stringWithFormat:@"inside %@, active %d, windows of its own %lu", NSBundle.mainBundle.bundleIdentifier, NSApp.active, NSApp.windows.count]);
    NSString *cases = [NSString stringWithContentsOfFile:@"/tmp/ask.txt" encoding:NSUTF8StringEncoding error:nil];
    [Ses9Ask run:[[cases stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet] componentsSeparatedByString:@"\n"]];
  });
}
