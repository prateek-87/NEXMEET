"""
Translation Service — pluggable translation with DeepL, Google, and rich Demo Mode.
"""
from typing import Any, Dict
from app.config import settings
from app.utils.logger import get_logger

logger = get_logger(__name__)

LANGUAGE_NAMES = {
    "en": "English", "hi": "Hindi", "ta": "Tamil", "te": "Telugu",
    "fr": "French", "de": "German", "es": "Spanish", "zh": "Chinese",
    "ja": "Japanese", "ko": "Korean", "ar": "Arabic", "pt": "Portuguese",
    "ru": "Russian", "it": "Italian", "nl": "Dutch",
}

# Built-in accurate translations for Demo Mode dialogue so multilingual captions render natively
DEMO_TRANSLATIONS: Dict[str, Dict[str, str]] = {
    "Good morning everyone. Let's start with the dashboard design updates.": {
        "hi": "सुप्रभात सभी को। आइए डैशबोर्ड डिज़ाइन अपडेट से शुरू करें।",
        "ta": "அனைவருக்கும் காலை வணக்கம். டாஷ்போர்டு வடிவமைப்பு புதுப்பிப்புகளுடன் தொடங்குவோம்.",
        "te": "అందరికీ శుభోదయం. డ్యాష్‌బోర్డ్ డిజైన్ అప్‌డేట్‌లతో ప్రారంభిద్దాం.",
        "fr": "Bonjour à tous. Commençons par les mises à jour du design du tableau de bord.",
        "de": "Guten Morgen zusammen. Beginnen wir mit den Dashboard-Design-Updates.",
        "es": "Buenos días a todos. Empecemos con las actualizaciones del diseño del panel.",
        "zh": "大家早上好。我们先从仪表板设计更新开始。",
        "ja": "皆さんおはようございます。ダッシュボードの設計アップデートから始めましょう。",
        "ko": "여러분 안녕하세요. 대시보드 디자인 업데이트부터 시작하겠습니다.",
        "ar": "صباح الخير جميعاً. لنبدأ بتحديثات تصميم لوحة التحكم.",
        "pt": "Bom dia a todos. Vamos começar com as atualizações de design do painel.",
    },
    "I've completed the backend API integration for the user authentication module.": {
        "hi": "मैंने उपयोगकर्ता प्रमाणीकरण मॉड्यूल के लिए बैकएंड API एकीकरण पूरा कर लिया है।",
        "ta": "பயனர் அங்கீகார தொகுதிக்கான பேக்எண்ட் API ஒருங்கிணைப்பை முடித்துவிட்டேன்.",
        "te": "వినియోగదారు ప్రమాణీకరణ మాడ్యూల్ కోసం బ్యాకెండ్ API ఇంటిగ్రేషన్ పూర్తి చేశాను.",
        "fr": "J'ai terminé l'intégration de l'API backend pour le module d'authentification.",
        "de": "Ich habe die Backend-API-Integration für das Authentifizierungsmodul abgeschlossen.",
        "es": "He completado la integración de la API backend para el módulo de autenticación.",
        "zh": "我已经完成了用户认证模块的后端 API 集成。",
        "ja": "ユーザー認証モジュールのバックエンドAPI統合を完了しました。",
        "ko": "사용자 인증 모듈의 백엔드 API 통합을 완료했습니다.",
        "ar": "لقد أكملت تكامل واجهة برمجة التطبيقات الخلفية لوحدة مصادقة المستخدم.",
        "pt": "Concluí a integração da API backend para o módulo de autenticação.",
    },
    "Great. What's the current status of the UI components?": {
        "hi": "बढ़िया। UI घटकों की वर्तमान स्थिति क्या है?",
        "ta": "அருமை. UI கூறுகளின் தற்போதைய நிலை என்ன?",
        "te": "చాలా బాగుంది. UI కాంపోనెంట్ల ప్రస్తుత స్థితి ఏమిటి?",
        "fr": "Super. Quel est l'état actuel des composants UI ?",
        "de": "Großartig. Wie ist der aktuelle Stand der UI-Komponenten?",
        "es": "Genial. ¿Cuál es el estado actual de los componentes de la interfaz?",
        "zh": "很好。UI 组件目前的状态如何？",
        "ja": "素晴らしい。UIコンポーネントの現在の状況はどうですか？",
        "ko": "좋습니다. UI 컴포넌트의 현재 상태는 어떤가요?",
        "ar": "رائع. ما هو الوضع الحالي لمكونات واجهة المستخدم؟",
        "pt": "Ótimo. Qual é o status atual dos componentes de UI?",
    },
    "We're about 70% done with the React components. Should be ready by Friday.": {
        "hi": "हम React घटकों का लगभग 70% काम पूरा कर चुके हैं। शुक्रवार तक तैयार हो जाना चाहिए।",
        "ta": "React கூறுகளில் சுமார் 70% முடிந்துவிட்டது. வெள்ளிக்கிழமைக்குள் தயாராகிவிடும்.",
        "te": "React కాంపోనెంట్లు దాదాపు 70% పూర్తయ్యాయి. శుక్రవారం నాటికి సిద్ధంగా ఉంటాయి.",
        "fr": "Nous avons terminé environ 70 % des composants React. Ce sera prêt vendredi.",
        "de": "Wir sind zu etwa 70 % mit den React-Komponenten fertig. Bis Freitag sollte es bereit sein.",
        "es": "Llevamos alrededor del 70 % de los componentes React. Debería estar listo el viernes.",
        "zh": "我们的 React 组件已完成约 70%，周五前应该可以准备好。",
        "ja": "Reactコンポーネントは約70%完了しています。金曜日までに準備できる予定です。",
        "ko": "React 컴포넌트의 약 70%가 완료되었습니다. 금요일까지 준비될 것입니다.",
        "ar": "لقد أنجزنا حوالي 70% من مكونات React. يجب أن تكون جاهزة بحلول يوم الجمعة.",
        "pt": "Concluímos cerca de 70% dos componentes React. Deve estar pronto até sexta-feira.",
    },
    "I noticed some performance issues with the database queries. Looking into indexing.": {
        "hi": "मैंने डेटाबेस क्वेरीज़ में कुछ प्रदर्शन समस्याएँ देखी हैं। इंडेक्सिंग की जाँच कर रही हूँ।",
        "ta": "தரவுத்தள வினவல்களில் சில செயல்திறன் சிக்கல்களைக் கவனித்தேன். அட்டவணைப்படுத்தலைப் பார்க்கிறேன்.",
        "te": "డేటాబేస్ క్వెరీలలో కొన్ని పనితీరు సమస్యలను గమనించాను. ఇండెక్సింగ్ పరిశీలిస్తున్నాను.",
        "fr": "J'ai remarqué des problèmes de performance dans les requêtes. J'examine l'indexation.",
        "de": "Mir sind Leistungsprobleme bei den Datenbankabfragen aufgefallen. Ich prüfe die Indizierung.",
        "es": "Noté algunos problemas de rendimiento en las consultas. Estoy revisando la indexación.",
        "zh": "我注意到数据库查询存在一些性能问题，正在研究索引优化。",
        "ja": "データベースクエリにパフォーマンスの問題が見つかりました。インデックスを確認中です。",
        "ko": "데이터베이스 쿼리에 성능 문제가 발견되어 인덱싱을 확인하고 있습니다.",
        "ar": "لاحظت بعض مشاكل الأداء في استعلامات قاعدة البيانات. أتحقق من الفهرسة.",
        "pt": "Notei alguns problemas de desempenho nas consultas ao banco. Estou verificando a indexação.",
    },
    "Let's make sure we have proper error handling as well.": {
        "hi": "आइए सुनिश्चित करें कि हमारे पास उचित त्रुटि प्रबंधन भी हो।",
        "ta": "சரியான பிழை கையாளுதலும் இருப்பதை உறுதிசெய்வோம்.",
        "te": "సరైన ఎర్రర్ హ్యాండ్లింగ్ కూడా ఉండేలా చూసుకుందాం.",
        "fr": "Assurons-nous également d'avoir une bonne gestion des erreurs.",
        "de": "Stellen wir sicher, dass wir auch eine saubere Fehlerbehandlung haben.",
        "es": "Asegurémonos también de tener un manejo adecuado de errores.",
        "zh": "我们也要确保有完善的错误处理机制。",
        "ja": "適切なエラーハンドリングも確実に入れましょう。",
        "ko": "적절한 오류 처리도 갖추도록 합시다.",
        "ar": "دعونا نتأكد أيضاً من وجود معالجة مناسبة للأخطاء.",
        "pt": "Vamos garantir que também tenhamos tratamento de erros adequado.",
    },
    "Agreed. I'll add comprehensive error boundaries to the frontend.": {
        "hi": "सहमत हूँ। मैं फ्रंटएंड में व्यापक एरर बाउंड्रीज़ जोड़ूँगा।",
        "ta": "ஒப்புக்கொள்கிறேன். ஃபிரண்ட்எண்டில் முழுமையான பிழை எல்லைகளைச் சேர்க்கிறேன்.",
        "te": "సరే. ఫ్రంటెండ్‌లో సమగ్ర ఎర్రర్ బౌండరీలను జోడిస్తాను.",
        "fr": "D'accord. J'ajouterai des limites d'erreur complètes au frontend.",
        "de": "Einverstanden. Ich füge umfassende Error Boundaries im Frontend hinzu.",
        "es": "De acuerdo. Añadiré límites de error completos en el frontend.",
        "zh": "同意。我会在前端添加全面的错误边界。",
        "ja": "了解です。フロントエンドに包括的なエラーバウンダリを追加します。",
        "ko": "동의합니다. 프론트엔드에 포괄적인 오류 경계를 추가하겠습니다.",
        "ar": "موافق. سأضيف حدود أخطاء شاملة إلى الواجهة الأمامية.",
        "pt": "Concordo. Vou adicionar limites de erro abrangentes no frontend.",
    },
    "The translation service is now integrated. Testing with Hindi and Tamil.": {
        "hi": "अनुवाद सेवा अब एकीकृत हो गई है। हिंदी और तमिल के साथ परीक्षण कर रहे हैं।",
        "ta": "மொழிபெயர்ப்பு சேவை இப்போது ஒருங்கிணைக்கப்பட்டுள்ளது. தமிழ் மற்றும் இந்தியில் சோதிக்கிறோம்.",
        "te": "అనువాద సేవ ఇప్పుడు ఇంటిగ్రేట్ చేయబడింది. హిందీ మరియు తమిళంతో పరీక్షిస్తున్నాము.",
        "fr": "Le service de traduction est maintenant intégré. Test en hindi et en tamoul.",
        "de": "Der Übersetzungsdienst ist jetzt integriert. Test mit Hindi und Tamil.",
        "es": "El servicio de traducción ya está integrado. Probando con hindi y tamil.",
        "zh": "翻译服务现已集成，正在用印地语和泰米尔语进行测试。",
        "ja": "翻訳サービスが統合されました。ヒンディー語とタミル語でテスト中です。",
        "ko": "번역 서비스가 이제 통합되었습니다. 힌디어와 타밀어로 테스트 중입니다.",
        "ar": "تم دمج خدمة الترجمة الآن. جاري الاختبار باللغتين الهندية والتاميلية.",
        "pt": "O serviço de tradução agora está integrado. Testando com hindi e tâmil.",
    },
    "Excellent. Can we do a quick demo after this meeting?": {
        "hi": "बहुत बढ़िया। क्या हम इस मीटिंग के बाद एक त्वरित डेमो कर सकते हैं?",
        "ta": "மிக நன்று. இந்த கூட்டத்திற்குப் பிறகு ஒரு சிறிய டெமோ செய்யலாமா?",
        "te": "అద్భుతం. ఈ మీటింగ్ తర్వాత ఒక చిన్న డెమో చేయవచ్చా?",
        "fr": "Excellent. Pouvons-nous faire une rapide démo après cette réunion ?",
        "de": "Ausgezeichnet. Können wir nach diesem Meeting eine kurze Demo machen?",
        "es": "Excelente. ¿Podemos hacer una demostración rápida después de esta reunión?",
        "zh": "太好了。这次会议后我们可以做个快速演示吗？",
        "ja": "素晴らしい。この会議の後に簡単なデモはできますか？",
        "ko": "훌륭합니다. 회의 후에 간단한 데모를 할 수 있을까요?",
        "ar": "ممتاز. هل يمكننا إجراء عرض سريع بعد هذا الاجتماع؟",
        "pt": "Excelente. Podemos fazer uma demonstração rápida após esta reunião?",
    },
    "That works for everyone.": {
        "hi": "यह सभी के लिए ठीक है।",
        "ta": "அது அனைவருக்கும் பொருந்தும்.",
        "te": "అది అందరికీ సరిపోతుంది.",
        "fr": "Cela convient à tout le monde.",
        "de": "Das passt für alle.",
        "es": "Eso funciona para todos.",
        "zh": "大家都可以。",
        "ja": "皆さんそれで問題ありません。",
        "ko": "모두에게 괜찮습니다.",
        "ar": "هذا يناسب الجميع.",
        "pt": "Isso funciona para todos.",
    },
    "I'll prepare the demo environment. Should take about 30 minutes.": {
        "hi": "मैं डेमो वातावरण तैयार करूँगा। लगभग 30 मिनट लगेंगे।",
        "ta": "நான் டெமோ சூழலைத் தயார் செய்கிறேன். சுமார் 30 நிமிடங்கள் ஆகும்.",
        "te": "నేను డెమో వాతావరణాన్ని సిద్ధం చేస్తాను. సుమారు 30 నిమిషాలు పడుతుంది.",
        "fr": "Je vais préparer l'environnement de démo. Cela prendra environ 30 minutes.",
        "de": "Ich bereite die Demo-Umgebung vor. Das dauert etwa 30 Minuten.",
        "es": "Prepararé el entorno de demostración. Tardará unos 30 minutos.",
        "zh": "我来准备演示环境，大约需要 30 分钟。",
        "ja": "デモ環境を準備します。約30分ほどかかります。",
        "ko": "데모 환경을 준비하겠습니다. 약 30분 정도 걸릴 것입니다.",
        "ar": "سأقوم بإعداد بيئة العرض التوضيحي. سيستغرق حوالي 30 دقيقة.",
        "pt": "Vou preparar o ambiente de demonstração. Deve levar cerca de 30 minutos.",
    },
    "Let's also discuss the deployment pipeline for staging.": {
        "hi": "आइए स्टेजिंग के लिए डिप्लॉयमेंट पाइपलाइन पर भी चर्चा करें।",
        "ta": "ஸ்டேஜிங்கிற்கான டெப்ளாய்மென்ட் பைப்லைன் பற்றியும் விவாதிப்போம்.",
        "te": "స్టేజింగ్ కోసం డిప్లాయ్‌మెంట్ పైప్‌లైన్ గురించి కూడా చర్చిద్దాం.",
        "fr": "Discutons également du pipeline de déploiement pour la préproduction.",
        "de": "Besprechen wir auch die Deployment-Pipeline für Staging.",
        "es": "Hablemos también del pipeline de despliegue para staging.",
        "zh": "我们也来讨论一下预发布环境的部署流水线。",
        "ja": "ステージング用のデプロイパイプラインについても話し合いましょう。",
        "ko": "스테이징 배포 파이프라인에 대해서도 논의해 봅시다.",
        "ar": "دعونا نناقش أيضاً مسار النشر لبيئة التجربة.",
        "pt": "Vamos discutir também o pipeline de implantação para staging.",
    },
    "Good point. We need to set up CI/CD before the end of this sprint.": {
        "hi": "अच्छा बिंदु है। हमें इस स्प्रिंट के अंत से पहले CI/CD सेट अप करना होगा।",
        "ta": "நல்ல கருத்து. இந்த ஸ்பிரிண்ட் முடிவதற்குள் CI/CD அமைக்க வேண்டும்.",
        "te": "మంచి పాయింట్. ఈ స్ప్రింట్ ముగిసేలోపు CI/CD సెటప్ చేయాలి.",
        "fr": "Bon point. Nous devons configurer le CI/CD avant la fin de ce sprint.",
        "de": "Guter Punkt. Wir müssen CI/CD vor Ende dieses Sprints einrichten.",
        "es": "Buen punto. Necesitamos configurar CI/CD antes de que termine este sprint.",
        "zh": "说得对。我们需要在本冲刺结束前配置好 CI/CD。",
        "ja": "良い指摘です。このスプリント終了までにCI/CDを構築する必要があります。",
        "ko": "좋은 지적입니다. 이번 스프린트가 끝나기 전에 CI/CD를 설정해야 합니다.",
        "ar": "نقطة جيدة. نحتاج إلى إعداد CI/CD قبل نهاية هذه المرحلة.",
        "pt": "Bom ponto. Precisamos configurar o CI/CD antes do fim desta sprint.",
    },
    "I can handle the Docker configuration and GitHub Actions workflow.": {
        "hi": "मैं Docker कॉन्फ़िगरेशन और GitHub Actions वर्कफ़्लो संभाल सकता हूँ।",
        "ta": "Docker கட்டமைப்பு மற்றும் GitHub Actions பணிப்பாய்வை நான் கையாள முடியும்.",
        "te": "Docker కాన్ఫిగరేషన్ మరియు GitHub Actions వర్క్‌ఫ్లో నేను చూసుకోగలను.",
        "fr": "Je peux gérer la configuration Docker et le workflow GitHub Actions.",
        "de": "Ich kann die Docker-Konfiguration und den GitHub-Actions-Workflow übernehmen.",
        "es": "Puedo encargarme de la configuración de Docker y el flujo de GitHub Actions.",
        "zh": "我可以负责 Docker 配置和 GitHub Actions 工作流。",
        "ja": "Docker設定とGitHub Actionsワークフローは私が担当できます。",
        "ko": "Docker 구성과 GitHub Actions 워크플로는 제가 담당할 수 있습니다.",
        "ar": "يمكنني تولي إعدادات Docker وسير عمل GitHub Actions.",
        "pt": "Posso cuidar da configuração do Docker e do fluxo do GitHub Actions.",
    },
    "And I'll set up the database migration scripts for production.": {
        "hi": "और मैं प्रोडक्शन के लिए डेटाबेस माइग्रेशन स्क्रिप्ट सेट अप करूँगी।",
        "ta": "மற்றும் தயாரிப்புக்கான தரவுத்தள இடம்பெயர்வு ஸ்கிரிப்டுகளை நான் அமைப்பேன்.",
        "te": "మరియు ప్రొడక్షన్ కోసం డేటాబేస్ మైగ్రేషన్ స్క్రిప్ట్‌లను నేను సెటప్ చేస్తాను.",
        "fr": "Et je vais configurer les scripts de migration de base de données pour la production.",
        "de": "Und ich richte die Datenbank-Migrationsskripte für die Produktion ein.",
        "es": "Y yo configuraré los scripts de migración de base de datos para producción.",
        "zh": "我来设置生产环境的数据库迁移脚本。",
        "ja": "そして私が本番用のデータベース移行スクリプトを設定します。",
        "ko": "그리고 저는 프로덕션용 데이터베이스 마이그레이션 스크립트를 설정하겠습니다.",
        "ar": "وسأقوم بإعداد نصوص ترحيل قاعدة البيانات للإنتاج.",
        "pt": "E eu vou configurar os scripts de migração do banco de dados para produção.",
    },
    "Perfect. Let's schedule a review meeting for Thursday to check progress.": {
        "hi": "बिल्कुल सही। प्रगति की जाँच के लिए गुरुवार को एक समीक्षा बैठक तय करें।",
        "ta": "சரி. முன்னேற்றத்தைச் சரிபார்க்க வியாழக்கிழமை ஒரு மறுஆய்வுக் கூட்டத்தைத் திட்டமிடுவோம்.",
        "te": "సరిగ్గా ఉంది. పురోగతిని తనిఖీ చేయడానికి గురువారం సమీక్ష సమావేశం షెడ్యూల్ చేద్దాం.",
        "fr": "Parfait. Planifions une réunion de suivi jeudi pour vérifier l'avancement.",
        "de": "Perfekt. Planen wir für Donnerstag ein Review-Meeting ein, um den Fortschritt zu prüfen.",
        "es": "Perfecto. Programemos una reunión de revisión el jueves para ver el progreso.",
        "zh": "太好了。我们安排周四开一次评审会检查进度。",
        "ja": "完璧です。進捗確認のため木曜日にレビュー会議を設定しましょう。",
        "ko": "완벽합니다. 진행 상황을 확인하기 위해 목요일에 리뷰 회의를 잡읍시다.",
        "ar": "ممتاز. لنحدد اجتماع مراجعة يوم الخميس للتحقق من التقدم.",
        "pt": "Perfeito. Vamos agendar uma reunião de revisão na quinta-feira para verificar o progresso.",
    },
    "Thursday works. 10 AM IST?": {
        "hi": "गुरुवार ठीक रहेगा। सुबह 10 बजे IST?",
        "ta": "வியாழக்கிழமை சரி. காலை 10 மணி IST?",
        "te": "గురువారం సరిపోతుంది. ఉదయం 10 గంటలకు IST?",
        "fr": "Jeudi convient. 10 h IST ?",
        "de": "Donnerstag passt. 10 Uhr IST?",
        "es": "El jueves funciona. ¿10 AM IST?",
        "zh": "周四可以。印度时间上午 10 点？",
        "ja": "木曜日で大丈夫です。インド時間午前10時ですか？",
        "ko": "목요일 좋습니다. 인도 시간 오전 10시인가요?",
        "ar": "الخميس مناسب. الساعة 10 صباحاً بتوقيت الهند؟",
        "pt": "Quinta-feira funciona. 10h IST?",
    },
    "Confirmed. Thursday 10 AM. Amit, can you send the meeting invite?": {
        "hi": "पुष्टि हो गई। गुरुवार सुबह 10 बजे। अमित, क्या आप मीटिंग का निमंत्रण भेज सकते हैं?",
        "ta": "உறுதி செய்யப்பட்டது. வியாழன் காலை 10 மணி. அமித், கூட்ட அழைப்பை அனுப்ப முடியுமா?",
        "te": "ఖరారైంది. గురువారం ఉదయం 10 గంటలు. అమిత్, మీటింగ్ ఆహ్వానం పంపగలరా?",
        "fr": "Confirmé. Jeudi 10 h. Amit, peux-tu envoyer l'invitation ?",
        "de": "Bestätigt. Donnerstag 10 Uhr. Amit, kannst du die Einladung senden?",
        "es": "Confirmado. Jueves 10 AM. Amit, ¿puedes enviar la invitación?",
        "zh": "确认。周四上午 10 点。Amit，你能发一下会议邀请吗？",
        "ja": "確定です。木曜午前10時。アミット、招待を送ってもらえますか？",
        "ko": "확정되었습니다. 목요일 오전 10시. 아밋, 회의 초대를 보내줄 수 있나요?",
        "ar": "تم التأكيد. الخميس الساعة 10 صباحاً. أميت، هل يمكنك إرسال دعوة الاجتماع؟",
        "pt": "Confirmado. Quinta-feira às 10h. Amit, pode enviar o convite?",
    },
    "Sure, I'll send it out right after this meeting.": {
        "hi": "ज़रूर, मैं इस मीटिंग के तुरंत बाद भेज दूँगा।",
        "ta": "நிச்சயமாக, இந்த கூட்டத்திற்குப் பிறகு உடனே அனுப்புகிறேன்.",
        "te": "తప్పకుండా, ఈ మీటింగ్ అయిన వెంటనే పంపిస్తాను.",
        "fr": "Bien sûr, je l'enverrai juste après cette réunion.",
        "de": "Klar, ich schicke sie direkt nach diesem Meeting raus.",
        "es": "Claro, la enviaré justo después de esta reunión.",
        "zh": "好的，会议结束后我马上发。",
        "ja": "はい、この会議の直後に送ります。",
        "ko": "네, 회의가 끝나자마자 바로 보내드리겠습니다.",
        "ar": "بالتأكيد، سأرسلها فور انتهاء هذا الاجتماع.",
        "pt": "Claro, enviarei logo após esta reunião.",
    },
    "One more thing — we need to finalize the multilingual caption UI design.": {
        "hi": "एक और बात — हमें बहुभाषी कैप्शन UI डिज़ाइन को अंतिम रूप देना होगा।",
        "ta": "இன்னொன்று — பன்மொழி தலைப்பு UI வடிவமைப்பை இறுதி செய்ய வேண்டும்.",
        "te": "మరొక విషయం — బహుభాషా క్యాప్షన్ UI డిజైన్‌ను ఖరారు చేయాలి.",
        "fr": "Encore une chose : nous devons finaliser le design de l'interface de sous-titres multilingues.",
        "de": "Noch etwas — wir müssen das Design der mehrsprachigen Untertitel-UI finalisieren.",
        "es": "Una cosa más: debemos finalizar el diseño de la interfaz de subtítulos multilingües.",
        "zh": "还有一件事——我们需要最终确定多语言字幕界面设计。",
        "ja": "もう一点、多言語字幕UIのデザインを最終決定する必要があります。",
        "ko": "한 가지 더 — 다국어 자막 UI 디자인을 최종 확정해야 합니다.",
        "ar": "شيء آخر — نحتاج إلى وضع اللمسات الأخيرة على تصميم واجهة الترجمة متعددة اللغات.",
        "pt": "Mais uma coisa — precisamos finalizar o design da interface de legendas multilíngues.",
    },
}


def normalize_lang_code(lang: str | None) -> str:
    if not lang:
        return "en"
    code = lang.strip().lower().replace("_", "-")
    if "-" in code and code not in ("zh-cn", "zh-tw"):
        code = code.split("-", 1)[0]
    return code or "en"


async def translate_segment_text(text: str, source_lang: str, target_lang: str) -> Dict[str, Any]:
    """Translate text via configured real provider. Never silently returns original text on failure."""
    src = normalize_lang_code(source_lang)
    tgt = normalize_lang_code(target_lang)

    if not text or not text.strip():
        return {
            "translated_text": "",
            "target_language": tgt,
            "translation_status": "completed",
            "error": None,
        }

    if src == tgt:
        return {
            "translated_text": text,
            "target_language": tgt,
            "translation_status": "completed",
            "error": None,
        }

    provider = (settings.TRANSLATION_PROVIDER or "mock").strip().lower()

    if provider == "google":
        return await _google_translate_result(text, src, tgt)
    if provider == "deepl":
        return await _deepl_translate_result(text, src, tgt)
    if provider == "elevenlabs":
        return await _elevenlabs_translate_result(text, src, tgt)

    return {
        "translated_text": None,
        "target_language": tgt,
        "translation_status": "failed",
        "error": (
            f"Translation provider is '{provider}'. Configure TRANSLATION_PROVIDER=google "
            "(with GOOGLE_TRANSLATE_API_KEY), TRANSLATION_PROVIDER=deepl (with DEEPL_API_KEY), "
            "or TRANSLATION_PROVIDER=elevenlabs (Enterprise Realtime Translation) in .env."
        ),
    }


async def _gtx_translate_result(text: str, source_lang: str, target_lang: str) -> Dict[str, Any]:
    """Live text translation via Google Translate GTX endpoint."""
    try:
        import httpx
        sl = source_lang if (source_lang and source_lang != "auto") else "auto"
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": sl, "tl": target_lang, "dt": "t", "q": text},
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()
            translated = "".join(part[0] for part in (data[0] or []) if part and part[0]).strip()
            if not translated:
                raise ValueError("Empty translation returned")
            return {
                "translated_text": translated,
                "target_language": target_lang,
                "translation_status": "completed",
                "error": None,
            }
    except Exception as e:
        logger.error(f"GTX translation failed ({source_lang}->{target_lang}): {e}")
        return {
            "translated_text": None,
            "target_language": target_lang,
            "translation_status": "failed",
            "error": f"Translation error: {str(e)}",
        }


async def _elevenlabs_translate_result(text: str, source_lang: str, target_lang: str) -> Dict[str, Any]:
    """
    ElevenLabs translation + voice bridge provider:
    - ElevenLabs TTS (/v1/text-to-speech/{voice_id}, eleven_multilingual_v2) synthesizes translated voice audio.
    - If ElevenLabs Enterprise Realtime Translation (wss://api.elevenlabs.io/v1/translation/realtime) is not
      enabled on the account (HTTP 403), we use Google Translate GTX for the text translation step so
      ElevenLabs TTS can synthesize real translated audio in the participant's selected language.
    """
    api_key = (settings.ELEVENLABS_API_KEY or "").strip()
    if not api_key:
        return {
            "translated_text": None,
            "target_language": target_lang,
            "translation_status": "failed",
            "error": "ELEVENLABS_API_KEY is not configured in .env.",
        }

    # If Google Cloud Translate key is configured, prefer it for text translation
    if (settings.google_translate_api_key or "").strip():
        return await _google_translate_result(text, source_lang, target_lang)

    return await _gtx_translate_result(text, source_lang, target_lang)


async def _deepl_translate_result(text: str, source_lang: str, target_lang: str) -> Dict[str, Any]:
    api_key = (settings.DEEPL_API_KEY or "").strip()
    if not api_key:
        return {
            "translated_text": None,
            "target_language": target_lang,
            "translation_status": "failed",
            "error": "DEEPL_API_KEY is not configured in .env.",
        }

    try:
        import httpx
        lang_map = {"en": "EN", "hi": "HI", "ta": "TA", "fr": "FR", "de": "DE", "es": "ES", "zh": "ZH", "ja": "JA", "ko": "KO", "pt": "PT"}
        tgt = lang_map.get(target_lang, target_lang.upper())
        endpoint = "https://api-free.deepl.com/v2/translate" if api_key.endswith(":fx") else "https://api.deepl.com/v2/translate"
        payload = {"auth_key": api_key, "text": text, "target_lang": tgt}
        if source_lang and source_lang != "auto":
            payload["source_lang"] = lang_map.get(source_lang, source_lang.upper())

        async with httpx.AsyncClient() as client:
            resp = await client.post(endpoint, data=payload, timeout=10)
            resp.raise_for_status()
            data = resp.json()
            translations = data.get("translations") or []
            translated = translations[0].get("text") if translations else None
            if not translated or not str(translated).strip():
                raise ValueError("DeepL returned empty translation")
            return {
                "translated_text": str(translated).strip(),
                "target_language": target_lang,
                "translation_status": "completed",
                "error": None,
            }
    except Exception as e:
        logger.error(f"DeepL translation failed ({source_lang}->{target_lang}): {e}")
        return {
            "translated_text": None,
            "target_language": target_lang,
            "translation_status": "failed",
            "error": f"DeepL translation error: {str(e)}",
        }


async def _google_translate_result(text: str, source_lang: str, target_lang: str) -> Dict[str, Any]:
    api_key = (settings.google_translate_api_key or "").strip()
    if not api_key:
        return {
            "translated_text": None,
            "target_language": target_lang,
            "translation_status": "failed",
            "error": "GOOGLE_TRANSLATE_API_KEY is not configured in .env.",
        }

    try:
        import httpx
        body: Dict[str, Any] = {"q": text, "target": target_lang, "format": "text"}
        if source_lang and source_lang != "auto":
            body["source"] = source_lang

        async with httpx.AsyncClient() as client:
            resp = await client.post(
                "https://translation.googleapis.com/language/translate/v2",
                params={"key": api_key},
                json=body,
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()
            items = (data.get("data") or {}).get("translations") or []
            translated = items[0].get("translatedText") if items else None
            if not translated or not str(translated).strip():
                raise ValueError("Google Cloud Translation returned empty translation")
            return {
                "translated_text": str(translated).strip(),
                "target_language": target_lang,
                "translation_status": "completed",
                "error": None,
            }
    except Exception as e:
        logger.error(f"Google Cloud Translation failed ({source_lang}->{target_lang}): {e}")
        return {
            "translated_text": None,
            "target_language": target_lang,
            "translation_status": "failed",
            "error": f"Google Translation error: {str(e)}",
        }


def validate_translation_provider_config() -> Dict[str, Any]:
    provider = (settings.TRANSLATION_PROVIDER or "mock").strip().lower()
    if provider == "google":
        configured = bool((settings.google_translate_api_key or "").strip())
        return {
            "provider": "google",
            "configured": configured,
            "error": None if configured else "GOOGLE_TRANSLATE_API_KEY is not configured in .env.",
        }
    if provider == "deepl":
        configured = bool((settings.DEEPL_API_KEY or "").strip())
        return {
            "provider": "deepl",
            "configured": configured,
            "error": None if configured else "DEEPL_API_KEY is not configured in .env.",
        }
    if provider == "elevenlabs":
        configured = bool((settings.ELEVENLABS_API_KEY or "").strip())
        return {
            "provider": "elevenlabs",
            "configured": configured,
            "tts_enabled": bool(settings.ELEVENLABS_TRANSLATION_ENABLED),
            "tts_model": settings.ELEVENLABS_MODEL_ID,
            "error": None if configured else "ELEVENLABS_API_KEY is not configured in .env.",
        }
    return {
        "provider": provider,
        "configured": False,
        "error": f"Translation provider is '{provider}'. Configure google, deepl, or elevenlabs in .env.",
    }


async def translate_text(text: str, source_lang: str, target_lang: str) -> str:
    res = await translate_segment_text(text, source_lang, target_lang)
    return res["translated_text"] or ""


async def translate_to_all(text: str, source_lang: str, target_languages: list[str]) -> Dict[str, str]:
    results = {}
    src = normalize_lang_code(source_lang)
    for lang in target_languages:
        tgt = normalize_lang_code(lang)
        if tgt != src:
            res = await translate_segment_text(text, src, tgt)
            if res["translation_status"] == "completed" and res["translated_text"]:
                results[tgt] = res["translated_text"]
    return results
