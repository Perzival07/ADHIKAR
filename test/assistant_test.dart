import 'dart:async';
import 'dart:convert';

import 'package:adhikar/core/services/assistant_api_client.dart';
import 'package:adhikar/core/services/settings_service.dart';
import 'package:adhikar/widgets/chat_assistant.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';

const source = {
  'chunk_id': 'c1',
  'scheme_id': 'pm_kisan',
  'name': 'PM-KISAN',
  'section': 'Benefit',
  'url': 'https://pmkisan.gov.in',
  'text': 'PM-KISAN gives 6000 rupees per year.',
};

String sse(List<(String, Object)> events) => events.map((e) => 'event: ${e.$1}\ndata: ${jsonEncode(e.$2)}\n\n').join();

String happyStream({String answer = 'You get 6000 rupees a year [1].'}) => sse([
  (
    'retrieval',
    {
      'sources': [source],
    },
  ),
  ('llm_token', {'delta': 'You get '}),
  ('llm_token', {'delta': '6000 rupees a year [1].'}),
  (
    'result',
    {
      'answer': answer,
      'sources': [source],
      'answer_language': 'en',
      'mode': 'rag',
      'trace_id': 't',
      'fallback_reason': null,
    },
  ),
]);

http.Response sseResponse(String body, [int status = 200]) =>
    http.Response.bytes(utf8.encode(body), status, headers: {'content-type': 'text/event-stream'});

AssistantApiClient apiWith(MockClientHandler h, {Future<String?> Function()? token}) =>
    AssistantApiClient(baseUrl: 'http://api.test/', client: MockClient(h), accessToken: token);

void main() {
  group('AssistantApiClient', () {
    test('streams sources, tokens and the final answer; sends question, trimmed history and language', () async {
      late http.Request sent;
      final api = apiWith((r) async {
        sent = r;
        return sseResponse(happyStream());
      }, token: () async => 'tok');
      final history = [for (var i = 0; i < 9; i++) AssistantTurn(i.isEven, i == 8 ? 'x' * 3000 : 'turn $i')];

      final events = await api.ask('How much is PM-KISAN?', history: history, language: 'hi').toList();

      expect(sent.url.toString(), 'http://api.test/v1/assistant/stream');
      expect(sent.headers['authorization'], 'Bearer tok');
      expect(sent.headers['X-Request-ID'], hasLength(32));
      final body = jsonDecode(sent.body) as Map<String, dynamic>;
      expect(body['message'], 'How much is PM-KISAN?');
      expect(body['language'], 'hi');
      expect(body.containsKey('scheme_id'), isFalse);
      final turns = body['history'] as List;
      expect(turns, hasLength(AssistantApiClient.maxHistory));
      expect(turns.first, {'role': 'assistant', 'content': 'turn 3'});
      expect((turns.last['content'] as String).length, AssistantApiClient.maxTurnChars);

      expect(events, hasLength(4));
      expect((events[0] as AssistantSources).sources.single.name, 'PM-KISAN');
      expect([for (final e in events.whereType<AssistantToken>()) e.delta].join(), 'You get 6000 rupees a year [1].');
      final done = (events.last as AssistantDone).answer;
      expect(done.answer, 'You get 6000 rupees a year [1].');
      expect(done.mode, 'rag');
      expect(done.sources.single.url, 'https://pmkisan.gov.in');
    });

    test('error event, HTTP errors, truncated streams and network failures become AssistantApiException', () async {
      Future<AssistantApiException> failure(MockClientHandler h) async {
        try {
          await apiWith(h).ask('q').drain<void>();
        } on AssistantApiException catch (e) {
          return e;
        }
        fail('expected AssistantApiException');
      }

      expect(
        (await failure(
          (_) async => sseResponse(
            sse([
              ('error', {'detail': 'retrieval-service unavailable'}),
            ]),
          ),
        )).message,
        'retrieval-service unavailable',
      );
      expect((await failure((_) async => sseResponse('', 429))).statusCode, 429);
      expect(
        (await failure(
          (_) async => sseResponse(
            sse([
              ('llm_token', {'delta': 'half'}),
            ]),
          ),
        )).message,
        contains('without an answer'),
      );
      expect((await failure((_) async => throw http.ClientException('offline'))).message, contains('network error'));
      expect(AssistantApiClient(baseUrl: '').isConfigured, isFalse);

      // a server that sends the sources and then goes silent
      final stalled = AssistantApiClient(
        baseUrl: 'http://api.test',
        idleTimeout: const Duration(milliseconds: 50),
        client: MockClient.streaming((_, _) async {
          final body = StreamController<List<int>>()
            ..add(
              utf8.encode(
                sse([
                  ('retrieval', {'sources': []}),
                ]),
              ),
            );
          return http.StreamedResponse(body.stream, 200);
        }),
      );
      final seen = <AssistantEvent>[];
      await expectLater(
        stalled.ask('q').forEach(seen.add),
        throwsA(isA<AssistantApiException>().having((e) => e.message, 'message', 'request timed out')),
      );
      expect(seen.single, isA<AssistantSources>());
    });
  });

  group('ChatAssistant widget', () {
    late SettingsService settings;

    setUp(() async {
      SharedPreferences.setMockInitialValues({});
      settings = SettingsService(aiAvailableOverride: true);
      await settings.init();
    });

    Future<void> openAndAsk(WidgetTester tester, AssistantApiClient api, String question) async {
      await tester.pumpWidget(
        MaterialApp(
          builder: (context, child) => ChatAssistantLayer(settings: settings, api: api, child: child!),
          home: const Scaffold(body: Text('home screen')),
        ),
      );
      expect(find.text('home screen'), findsOneWidget);
      await tester.tap(find.byIcon(Icons.chat_bubble_outline));
      await tester.pumpAndSettle();
      await tester.enterText(find.byType(TextField), question);
      await tester.tap(find.byIcon(Icons.send));
      await tester.pumpAndSettle();
    }

    testWidgets('shows the answer with numbered sources and keeps the conversation as history', (tester) async {
      final bodies = <Map<String, dynamic>>[];
      final api = apiWith((r) async {
        bodies.add(jsonDecode(r.body) as Map<String, dynamic>);
        return sseResponse(happyStream());
      });
      await openAndAsk(tester, api, 'How much is PM-KISAN?');

      expect(find.text('How much is PM-KISAN?'), findsOneWidget);
      expect(find.text('You get 6000 rupees a year [1].'), findsOneWidget);
      expect(find.text('[1] PM-KISAN — Benefit'), findsOneWidget);
      await tester.tap(find.text('[1] PM-KISAN — Benefit'));
      await tester.pumpAndSettle();
      expect(find.text('PM-KISAN gives 6000 rupees per year.'), findsOneWidget);

      await tester.enterText(find.byType(TextField), 'Which documents?');
      await tester.tap(find.byIcon(Icons.send));
      await tester.pumpAndSettle();
      expect(bodies.last['history'], [
        {'role': 'user', 'content': 'How much is PM-KISAN?'},
        {'role': 'assistant', 'content': 'You get 6000 rupees a year [1].'},
      ]);

      await tester.tap(find.byIcon(Icons.refresh));
      await tester.pumpAndSettle();
      expect(find.text('How much is PM-KISAN?'), findsNothing);
    });

    testWidgets('uses the app language for the request and the UI', (tester) async {
      await settings.setLanguage('hi');
      final bodies = <Map<String, dynamic>>[];
      await openAndAsk(
        tester,
        apiWith((r) async {
          bodies.add(jsonDecode(r.body) as Map<String, dynamic>);
          return sseResponse(happyStream(answer: 'आपको हर साल 6000 रुपये मिलते हैं [1]।'));
        }),
        'पीएम किसान?',
      );
      expect(bodies.single['language'], 'hi');
      expect(find.text('अधिकार सहायक'), findsOneWidget);
      expect(find.text('आपको हर साल 6000 रुपये मिलते हैं [1]।'), findsOneWidget);
    });

    testWidgets('a failed exchange shows a friendly message and is left out of the history', (tester) async {
      final bodies = <Map<String, dynamic>>[];
      var fail = true;
      await openAndAsk(
        tester,
        apiWith((r) async {
          bodies.add(jsonDecode(r.body) as Map<String, dynamic>);
          return fail ? sseResponse('', 503) : sseResponse(happyStream());
        }),
        'first',
      );
      expect(find.textContaining('assistant is unavailable'), findsOneWidget);

      fail = false;
      await tester.enterText(find.byType(TextField), 'second');
      await tester.tap(find.byIcon(Icons.send));
      await tester.pumpAndSettle();
      expect(bodies, hasLength(2));
      expect(bodies.last['message'], 'second');
      expect(bodies.last['history'], isEmpty);
      expect(find.text('You get 6000 rupees a year [1].'), findsOneWidget);
    });

    testWidgets('the panel moves above the on-screen keyboard', (tester) async {
      tester.view.physicalSize = const Size(1080, 2400);
      tester.view.devicePixelRatio = 2.625; // 411 x 914 logical, a Pixel 7
      tester.view.viewInsets = const FakeViewPadding(bottom: 840); // 320 logical
      addTearDown(tester.view.reset);
      await openAndAsk(tester, apiWith((r) async => sseResponse(happyStream())), 'PM-KISAN?');

      final keyboardTop = 914.3 - 320;
      expect(tester.getRect(find.byType(TextField)).bottom, lessThan(keyboardTop));
      expect(tester.getRect(find.byIcon(Icons.send)).bottom, lessThan(keyboardTop));
      expect(tester.takeException(), isNull); // no overflow from the shorter panel
    });
  });
}
