import 'dart:async';
import 'dart:convert';

import 'package:http/http.dart' as http;

import '../config/rag_config.dart';
import 'recommendation_api_client.dart';

class AssistantApiException implements Exception {
  final String message;
  final int? statusCode;
  const AssistantApiException(this.message, {this.statusCode});

  @override
  String toString() => 'AssistantApiException($message${statusCode != null ? ', HTTP $statusCode' : ''})';
}

/// One retrieved passage; the answer cites it as [index + 1].
class AssistantSource {
  final String chunkId;
  final String schemeId;
  final String name;
  final String section;
  final String url;
  final String text;
  const AssistantSource({required this.chunkId, required this.schemeId, this.name = '', this.section = '', this.url = '', this.text = ''});

  factory AssistantSource.fromJson(Map<String, dynamic> j) => AssistantSource(
    chunkId: '${j['chunk_id']}',
    schemeId: '${j['scheme_id']}',
    name: (j['name'] as String?) ?? '',
    section: (j['section'] as String?) ?? '',
    url: (j['url'] as String?) ?? '',
    text: (j['text'] as String?) ?? '',
  );
}

class AssistantAnswer {
  final String answer;
  final List<AssistantSource> sources;
  final String language;

  /// rag | retrieval_only (model unavailable: matching passages only) | no_documents
  final String mode;
  const AssistantAnswer({required this.answer, this.sources = const [], this.language = 'en', this.mode = 'rag'});

  factory AssistantAnswer.fromJson(Map<String, dynamic> j) => AssistantAnswer(
    answer: '${j['answer']}',
    sources: [for (final s in (j['sources'] as List? ?? const [])) AssistantSource.fromJson(s as Map<String, dynamic>)],
    language: (j['answer_language'] as String?) ?? 'en',
    mode: (j['mode'] as String?) ?? 'rag',
  );
}

/// Events of POST /v1/assistant/stream, in order: sources, tokens..., done.
sealed class AssistantEvent {
  const AssistantEvent();
}

class AssistantSources extends AssistantEvent {
  final List<AssistantSource> sources;
  const AssistantSources(this.sources);
}

class AssistantToken extends AssistantEvent {
  final String delta;
  const AssistantToken(this.delta);
}

class AssistantDone extends AssistantEvent {
  final AssistantAnswer answer;
  const AssistantDone(this.answer);
}

/// A previous message of the conversation.
class AssistantTurn {
  final bool fromUser;
  final String content;
  const AssistantTurn(this.fromUser, this.content);
}

/// Talks to recommendation-service's in-app assistant (POST /v1/assistant/stream, server-sent events).
///
/// Privacy: only the question, earlier turns of this conversation and the language are sent; no profile.
class AssistantApiClient {
  static const maxHistory = 6;
  static const maxTurnChars = 1500;

  final String baseUrl;

  /// Longest wait for the next event; a local model may need a while to load before the first token.
  final Duration idleTimeout;
  final http.Client _http;
  final Future<String?> Function()? accessToken;

  AssistantApiClient({String? baseUrl, http.Client? client, this.idleTimeout = const Duration(minutes: 3), this.accessToken})
    : baseUrl = (baseUrl ?? RagConfig.apiUrl).trim().replaceAll(RegExp(r'/+$'), ''),
      _http = client ?? http.Client();

  bool get isConfigured => baseUrl.isNotEmpty;

  Stream<AssistantEvent> ask(String message, {List<AssistantTurn> history = const [], String language = 'en', String? schemeId}) async* {
    if (!isConfigured) throw const AssistantApiException('RAG_API_URL is not configured');
    final turns = history.length > maxHistory ? history.sublist(history.length - maxHistory) : history;
    final req = http.Request('POST', Uri.parse('$baseUrl/v1/assistant/stream'))
      ..headers.addAll({
        'content-type': 'application/json',
        'accept': 'text/event-stream',
        'X-Request-ID': RecommendationApiClient.newRequestId(),
      })
      ..body = jsonEncode({
        'message': message,
        'history': [
          for (final t in turns)
            {
              'role': t.fromUser ? 'user' : 'assistant',
              'content': t.content.length > maxTurnChars ? t.content.substring(0, maxTurnChars) : t.content,
            },
        ],
        'language': language,
        'scheme_id': ?schemeId,
      });
    try {
      final token = accessToken == null ? null : await accessToken!();
      if (token != null) req.headers['authorization'] = 'Bearer $token';
      final res = await _http.send(req).timeout(idleTimeout);
      if (res.statusCode != 200) {
        throw AssistantApiException(res.statusCode == 429 ? 'too many requests' : 'unexpected response', statusCode: res.statusCode);
      }
      String? event;
      var answered = false;
      final data = StringBuffer();
      // Idle timeout per line (not Stream.timeout: its done event never arrives under the widget tester's fake async).
      final lines = StreamIterator(res.stream.transform(utf8.decoder).transform(const LineSplitter()));
      try {
        while (await lines.moveNext().timeout(idleTimeout)) {
          final line = lines.current;
          if (line.startsWith('event:')) {
            event = line.substring(6).trim();
          } else if (line.startsWith('data:')) {
            data.write(line.substring(5).trimLeft());
          } else if (line.isEmpty && data.isNotEmpty) {
            final body = jsonDecode(data.toString()) as Map<String, dynamic>;
            data.clear();
            switch (event) {
              case 'retrieval':
                yield AssistantSources([
                  for (final s in (body['sources'] as List? ?? const [])) AssistantSource.fromJson(s as Map<String, dynamic>),
                ]);
              case 'llm_token':
                yield AssistantToken('${body['delta']}');
              case 'result':
                yield AssistantDone(AssistantAnswer.fromJson(body));
                answered = true; // keep reading: the server closes the stream right after `result`
              case 'error':
                throw AssistantApiException('${body['detail']}');
            }
            event = null;
          }
        }
      } finally {
        unawaited(lines.cancel()); // no-op after the natural end; frees the connection on errors and timeouts
      }
      if (!answered) throw const AssistantApiException('stream ended without an answer');
    } on AssistantApiException {
      rethrow;
    } on TimeoutException {
      throw const AssistantApiException('request timed out');
    } on FormatException catch (e) {
      throw AssistantApiException('malformed response: ${e.message}');
    } on TypeError catch (e) {
      throw AssistantApiException('unexpected response shape: $e');
    } catch (e) {
      throw AssistantApiException('network error: ${e.runtimeType}');
    }
  }

  void close() => _http.close();
}
