import 'package:flutter/material.dart';
import 'package:url_launcher/url_launcher.dart';

import '../core/localization/app_translations.dart';
import '../core/services/assistant_api_client.dart';
import '../core/services/settings_service.dart';

class _Msg {
  final bool fromUser;
  final bool greeting;
  String text;
  List<AssistantSource> sources = const [];
  bool streaming;
  bool failed = false;
  bool inHistory = true; // false for a failed exchange (question and reply)
  _Msg(this.fromUser, this.text, {this.greeting = false, this.streaming = false});
}

/// Hosts the floating assistant above every route. Use it in [MaterialApp.builder]; it brings its own [Overlay]
/// (tooltips, text selection) because the builder sits above the Navigator's overlay.
class ChatAssistantLayer extends StatefulWidget {
  final Widget child;
  final SettingsService settings;
  final Future<String?> Function()? accessToken;
  final AssistantApiClient? api;
  const ChatAssistantLayer({super.key, required this.child, required this.settings, this.accessToken, this.api});

  @override
  State<ChatAssistantLayer> createState() => _ChatAssistantLayerState();
}

class _ChatAssistantLayerState extends State<ChatAssistantLayer> {
  late final OverlayEntry _entry = OverlayEntry(
    builder: (_) => Stack(
      children: [ChatAssistant(settings: widget.settings, accessToken: widget.accessToken, api: widget.api)],
    ),
  );

  @override
  void dispose() {
    _entry
      ..remove() // the Overlay is already unmounted here (children go first); this only detaches the entry
      ..dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => Stack(
    fit: StackFit.expand,
    children: [
      widget.child,
      Overlay(initialEntries: [_entry]),
    ],
  );
}

/// Floating chat icon (bottom-right) that expands into a chat panel backed by recommendation-service /v1/assistant.
class ChatAssistant extends StatefulWidget {
  final SettingsService settings;
  final Future<String?> Function()? accessToken;
  final AssistantApiClient? api;
  const ChatAssistant({super.key, required this.settings, this.accessToken, this.api});

  @override
  State<ChatAssistant> createState() => _ChatAssistantState();
}

class _ChatAssistantState extends State<ChatAssistant> {
  late final AssistantApiClient _api = widget.api ?? AssistantApiClient(accessToken: widget.accessToken);
  final _controller = TextEditingController();
  final _scroll = ScrollController();
  late final List<_Msg> _messages = [_greeting()];
  bool _open = false;
  bool _busy = false;

  String _t(String key) => AppStrings.get(key, widget.settings.currentLanguage);
  _Msg _greeting() => _Msg(false, '', greeting: true);

  @override
  void dispose() {
    _controller.dispose();
    _scroll.dispose();
    if (widget.api == null) _api.close();
    super.dispose();
  }

  void _scrollToEnd() {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (_scroll.hasClients) _scroll.jumpTo(_scroll.position.maxScrollExtent);
    });
  }

  Future<void> _send() async {
    final text = _controller.text.trim();
    if (text.isEmpty || _busy) return;
    final history = [
      for (final m in _messages)
        if (!m.greeting && m.inHistory) AssistantTurn(m.fromUser, m.text),
    ];
    final question = _Msg(true, text);
    final reply = _Msg(false, '', streaming: true);
    setState(() {
      _messages
        ..add(question)
        ..add(reply);
      _busy = true;
      _controller.clear();
    });
    _scrollToEnd();
    try {
      await for (final event in _api.ask(text, history: history, language: widget.settings.currentLanguage)) {
        if (!mounted) return;
        setState(() {
          switch (event) {
            case AssistantSources(:final sources):
              reply.sources = sources;
            case AssistantToken(:final delta):
              reply.text += delta;
            case AssistantDone(:final answer):
              reply.text = answer.answer;
              reply.sources = answer.sources;
          }
        });
        _scrollToEnd();
      }
    } on AssistantApiException catch (e) {
      debugPrint('assistant: $e');
      reply
        ..text = _t('chat_unavailable')
        ..sources = const []
        ..failed = true
        ..inHistory = false;
      question.inHistory = false;
    }
    if (!mounted) return;
    setState(() {
      reply.streaming = false;
      _busy = false;
    });
    _scrollToEnd();
  }

  void _clear() => setState(() {
    _messages
      ..clear()
      ..add(_greeting());
  });

  @override
  Widget build(BuildContext context) {
    final size = MediaQuery.sizeOf(context);
    // This layer sits above every Scaffold, so nothing resizes it for the on-screen keyboard: lift it ourselves.
    final keyboard = MediaQuery.viewInsetsOf(context).bottom;
    final panelW = (size.width - 32).clamp(280.0, 400.0);
    // room left above the keyboard, minus the status bar, the FAB (56), the gap (12) and both margins (16 + 16)
    final panelH = (size.height - keyboard - MediaQuery.paddingOf(context).top - 100).clamp(160.0, 560.0);
    return Positioned(
      right: 16,
      bottom: 16 + keyboard,
      child: ListenableBuilder(
        listenable: widget.settings,
        builder: (context, _) => Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.end,
          children: [
            if (_open)
              Directionality(
                textDirection: widget.settings.isRtl ? TextDirection.rtl : TextDirection.ltr,
                child: _panel(context, panelW, panelH),
              ),
            if (_open) const SizedBox(height: 12),
            FloatingActionButton(
              heroTag: 'chat_assistant_fab',
              tooltip: _t(_open ? 'chat_close' : 'chat_open'),
              onPressed: () => setState(() => _open = !_open),
              child: AnimatedSwitcher(
                duration: const Duration(milliseconds: 200),
                child: Icon(_open ? Icons.close : Icons.chat_bubble_outline, key: ValueKey(_open)),
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _panel(BuildContext context, double w, double h) {
    final scheme = Theme.of(context).colorScheme;
    return Material(
      elevation: 8,
      borderRadius: BorderRadius.circular(16),
      color: scheme.surface,
      clipBehavior: Clip.antiAlias,
      child: SizedBox(
        width: w,
        height: h,
        child: Column(
          children: [
            Container(
              color: scheme.primary,
              padding: const EdgeInsets.fromLTRB(16, 6, 4, 6),
              child: Row(
                children: [
                  Icon(Icons.smart_toy_outlined, color: scheme.onPrimary),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Text(
                      _t('chat_title'),
                      style: TextStyle(color: scheme.onPrimary, fontWeight: FontWeight.w600, fontSize: 16),
                    ),
                  ),
                  IconButton(
                    tooltip: _t('chat_clear'),
                    onPressed: _busy ? null : _clear,
                    icon: Icon(Icons.refresh, color: scheme.onPrimary),
                  ),
                ],
              ),
            ),
            Expanded(
              child: ListView.builder(
                controller: _scroll,
                padding: const EdgeInsets.all(12),
                itemCount: _messages.length,
                itemBuilder: (_, i) => _bubble(context, _messages[i]),
              ),
            ),
            Padding(
              padding: const EdgeInsets.fromLTRB(12, 4, 8, 4),
              child: Row(
                children: [
                  Expanded(
                    child: TextField(
                      controller: _controller,
                      enabled: !_busy,
                      maxLength: 1000,
                      onSubmitted: (_) => _send(),
                      textInputAction: TextInputAction.send,
                      decoration: InputDecoration(
                        hintText: _t('chat_hint'),
                        isDense: true,
                        counterText: '',
                        border: const OutlineInputBorder(),
                      ),
                    ),
                  ),
                  IconButton(onPressed: _busy ? null : _send, icon: const Icon(Icons.send)),
                ],
              ),
            ),
            Padding(
              padding: const EdgeInsets.fromLTRB(12, 0, 12, 8),
              child: Text(_t('chat_disclaimer'), style: TextStyle(fontSize: 10.5, color: scheme.onSurfaceVariant)),
            ),
          ],
        ),
      ),
    );
  }

  Widget _bubble(BuildContext context, _Msg m) {
    final scheme = Theme.of(context).colorScheme;
    final text = m.greeting ? _t('chat_greeting') : (m.text.isEmpty && m.streaming ? _t('chat_thinking') : m.text);
    return Align(
      alignment: m.fromUser ? AlignmentDirectional.centerEnd : AlignmentDirectional.centerStart,
      child: Container(
        margin: const EdgeInsets.only(bottom: 8),
        constraints: const BoxConstraints(maxWidth: 320),
        // A Material (not a decorated box) so the source tiles' ink is painted on the bubble.
        child: Material(
          color: m.fromUser ? scheme.primary : (m.failed ? scheme.errorContainer : scheme.surfaceContainerHighest),
          borderRadius: BorderRadius.circular(12),
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                SelectableText(
                  text,
                  style: TextStyle(
                    color: m.fromUser ? scheme.onPrimary : (m.failed ? scheme.onErrorContainer : scheme.onSurface),
                    fontStyle: m.text.isEmpty && m.streaming ? FontStyle.italic : null,
                  ),
                ),
                if (m.sources.isNotEmpty && !(m.streaming && m.text.isEmpty)) ...[
                  const SizedBox(height: 6),
                  Text(_t('chat_sources'), style: TextStyle(fontSize: 12, color: scheme.onSurfaceVariant)),
                  for (var i = 0; i < m.sources.length; i++) _source(i + 1, m.sources[i]),
                ],
              ],
            ),
          ),
        ),
      ),
    );
  }

  Widget _source(int n, AssistantSource s) {
    final title = '[$n] ${s.name}${s.section.isEmpty ? '' : ' — ${s.section}'}';
    final url = Uri.tryParse(s.url);
    return Theme(
      data: Theme.of(context).copyWith(dividerColor: Colors.transparent),
      child: ExpansionTile(
        dense: true,
        tilePadding: EdgeInsets.zero,
        childrenPadding: const EdgeInsets.only(bottom: 6),
        expandedCrossAxisAlignment: CrossAxisAlignment.start,
        title: Text(title, style: const TextStyle(fontSize: 12)),
        children: [
          Text(s.text, style: const TextStyle(fontSize: 12)),
          if (url != null && url.hasScheme)
            TextButton.icon(
              style: TextButton.styleFrom(padding: EdgeInsets.zero, visualDensity: VisualDensity.compact),
              onPressed: () => launchUrl(url, mode: LaunchMode.externalApplication),
              icon: const Icon(Icons.open_in_new, size: 14),
              label: Text(_t('apply_online'), style: const TextStyle(fontSize: 12)),
            ),
        ],
      ),
    );
  }
}
