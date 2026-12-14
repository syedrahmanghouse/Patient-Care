import 'package:firebase_messaging/firebase_messaging.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:patient_care/fcm/fcm_setup.dart';

void main() {
  const visible = RemoteMessage(
    data: {'kind': 'alert.new', 'type': 'WATER'},
    notification: RemoteNotification(title: 'Test', body: 'Background'),
  );

  test('show a local banner only when the OS is not already displaying it',
      () async {
    expect(shouldDisplayLocally(visible, inBackground: false), isTrue);
    expect(shouldDisplayLocally(visible, inBackground: true), isFalse);
    await firebaseBackgroundHandler(visible);
  });

  test('acknowledgements stay silent in both states', () async {
    const ack = RemoteMessage(data: {'kind': 'alert.ack'});
    expect(shouldDisplayLocally(ack, inBackground: false), isFalse);
    expect(shouldDisplayLocally(ack, inBackground: true), isFalse);
    await firebaseBackgroundHandler(ack);
  });

  test('older data-only patient alerts still render locally', () {
    const legacy = RemoteMessage(data: {
      'kind': 'alert.new',
      'type': 'EMERGENCY',
      'title': 'Test',
    });
    expect(shouldDisplayLocally(legacy, inBackground: true), isTrue);
    expect(shouldDisplayLocally(legacy, inBackground: false), isTrue);
  });
}
