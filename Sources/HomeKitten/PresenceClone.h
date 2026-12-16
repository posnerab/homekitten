// Private Mac Catalyst extension. Never use an empty or caller-provided user list.
#import <HomeKit/HMPresenceEvent.h>

#import <HomeKit/HMUser.h>
@interface HMUser (HomeKittenMember)
- (instancetype)initWithUserID:(NSString *)identifier name:(NSString *)name uuid:(NSUUID *)uuid home:(id)home;
@end

@interface HMPresenceEvent (HomeKittenPresence)
- (instancetype)initWithPresenceEventType:(HMPresenceEventType)type
                         presenceUserType:(HMPresenceEventUserType)scope
                                    users:(NSArray<HMUser *> *)users;
- (NSDictionary *)_serializeForAdd;
@end

static inline HMPresenceEvent * _Nullable HKClonePresence(HMPresenceEvent * _Nonnull original,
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
        HMPresenceEvent *event = [[HMPresenceEvent alloc] initWithPresenceEventType:original.presenceEventType
            presenceUserType:HMPresenceEventUserTypeCustomUsers users:members];
        NSArray *encoded = [event _serializeForAdd][@"kPresenceEventUsers"];
        if (![encoded isKindOfClass:NSArray.class] || encoded.count != users.count ||
            ![[NSSet setWithArray:encoded] isEqualToSet:[NSSet setWithArray:[users valueForKey:@"UUIDString"]]]) return nil;
        return event;
    } @catch (NSException *exception) {
        return nil;
    }
}
