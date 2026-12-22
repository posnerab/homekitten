// Private Mac Catalyst extension. Never use an empty or caller-provided user list.
#import <HomeKit/HMPresenceEvent.h>

#import <HomeKit/HMUser.h>
#import <HomeKit/HMHome.h>
@interface HMUser (HomeKittenMember)
- (instancetype)initWithUserID:(NSString *)identifier name:(NSString *)name uuid:(NSUUID *)uuid home:(id)home;
@end

@interface HMPresenceEvent (HomeKittenPresence)
- (instancetype)initWithPresenceEventType:(HMPresenceEventType)type
                         presenceUserType:(HMPresenceEventUserType)scope
                                    users:(NSArray<HMUser *> *)users;
- (NSDictionary *)_serializeForAdd;
@end

// Only inspect membership exposed to this signed client. No account handles.
static inline NSArray<HMUser *> * _Nonnull HKHomePeople(HMHome * _Nonnull home) {
    @try {
        NSMutableArray *members = [NSMutableArray arrayWithObject:home.currentUser];
        if ([home respondsToSelector:NSSelectorFromString(@"users")]) {
            for (id member in [home valueForKey:@"users"]) {
                if ([member isKindOfClass:HMUser.class] && ![members containsObject:member]) [members addObject:member];
            }
        }
        return members;
    } @catch (NSException *exception) { return @[]; }
}

static inline NSArray<NSString *> * _Nullable HKPresenceMembers(HMPresenceEvent * _Nonnull event) {
    @try {
        if (![event respondsToSelector:@selector(_serializeForAdd)]) return nil;
        NSArray *ids = [event _serializeForAdd][@"kPresenceEventUsers"];
        if (![ids isKindOfClass:NSArray.class] || !ids.count) return nil;
        for (id value in ids) if (![value isKindOfClass:NSString.class]) return nil;
        return ids;
    } @catch (NSException *exception) { return nil; }
}

static inline HMPresenceEvent * _Nullable HKSelectedPresence(HMPresenceEventType direction,
                                                          NSArray<NSUUID *> * _Nonnull users) {
    @try {
        if (!users.count || ![HMPresenceEvent instancesRespondToSelector:
                @selector(initWithPresenceEventType:presenceUserType:users:)] ||
                ![HMPresenceEvent instancesRespondToSelector:@selector(_serializeForAdd)]) return nil;
        if (![HMUser instancesRespondToSelector:@selector(initWithUserID:name:uuid:home:)]) return nil;
        // Only UUIDs are serialized. Do not resolve account handles or display names.
        NSMutableArray *members = [NSMutableArray array];
        for (NSUUID *uuid in users) {
            [members addObject:[[HMUser alloc] initWithUserID:@"" name:@"" uuid:uuid home:nil]];
        }
        HMPresenceEvent *event = [[HMPresenceEvent alloc] initWithPresenceEventType:direction
            presenceUserType:HMPresenceEventUserTypeCustomUsers users:members];
        NSArray *encoded = [event _serializeForAdd][@"kPresenceEventUsers"];
        if (![encoded isKindOfClass:NSArray.class] || encoded.count != users.count ||
            ![[NSSet setWithArray:encoded] isEqualToSet:[NSSet setWithArray:[users valueForKey:@"UUIDString"]]]) return nil;
        return event;
    } @catch (NSException *exception) {
        return nil;
    }
}
