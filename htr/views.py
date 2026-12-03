from django.shortcuts import render, redirect
import cv2 
import numpy as np 
from django.core.files.base import ContentFile
from .models import UploadedImage
from .forms import ImageUploadForm
from django.contrib.auth.forms import UserCreationForm, AuthenticationForm
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
import os
from django.shortcuts import get_object_or_404
from django.http import JsonResponse
from skimage.filters import threshold_sauvola
from kraken import blla
from kraken.lib import vgsl
from PIL import Image
import json
from django.http import HttpResponse
from django.template.loader import render_to_string
import io
from functools import lru_cache
import torch
from transformers import VisionEncoderDecoderModel, PreTrainedTokenizerFast, TrOCRProcessor
import joblib
import torch
import re
import pandas as pd
import numpy as np
from kraken.lib import segmentation as kraken_segmentation
import json
from PIL import ImageDraw
import pickle
import regex as re_regex  # rename to avoid clashing with stdlib `re` already imported above
from .config import * 
from .utils.trie import load_trie, TrieNode
import requests
from paddleocr import TextDetection   # imported only when Paddle is used
from .prompts import SUMMARY_PROMPT, EXPLAIN_PROMPT
from .models import UploadedImage, Batch
from django.db.models import Count
from django.db.models import Count, Prefetch
from django.utils.datastructures import MultiValueDict
from importlib.metadata import version as pkg_version
from django.utils import timezone


### path defined in the .env file
KRAKEN_MODEL_PATH =  os.environ.get('KRAKEN_MODEL_PATH')
QWEN_API_KEY = os.environ.get('QWEN_API_KEY')
# qwen
QWEN_BASE_URL = (os.environ.get('QWEN_BASE_URL') or '').rstrip('/')
if QWEN_BASE_URL.endswith('/chat/completions'):
    QWEN_BASE_URL = QWEN_BASE_URL[: -len('/chat/completions')]

QWEN_MODEL = os.environ.get('QWEN_MODEL', 'Qwen/Qwen3.8-27B')

GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY')
GEMINI_MODEL = os.environ.get('GEMINI_MODEL', 'gemini-2.5-flash')

GPT_OSS_BASE_URL = (os.environ.get('GPT_OSS_BASE_URL') or 'https://api.ai.nws.netways.de/v1').rstrip('/')
GPT_OSS_MODEL = os.environ.get('GPT_OSS_MODEL', 'openai/gpt-oss-20b')


# every provider speaks the OpenAI /chat/completions format
SUMMARY_PROVIDERS = {
    'qwen': {
        'label': 'Qwen',
        'api_key': QWEN_API_KEY,
        'base_url': QWEN_BASE_URL,
        'model': QWEN_MODEL,
        'extra': {'chat_template_kwargs': {'enable_thinking': False}},  # vLLM only
        'suffix': '\n/no_think',
        'key_field': 'netways_key'
    },
    'gpt_oss': {
        'label': 'GPT-OSS',
        'api_key': QWEN_API_KEY,          # same key as Qwen
        'base_url': GPT_OSS_BASE_URL,
        'model': GPT_OSS_MODEL,
        'extra': {'reasoning_effort': 'low'},
        'suffix': '',
        'key_field': 'netways_key'
    },
    'gemini': {
        'label': 'Gemini',
        'api_key': GEMINI_API_KEY,
        'base_url': 'https://generativelanguage.googleapis.com/v1beta/openai',
        'model': GEMINI_MODEL,
        'extra': {},
        'suffix': '',
        'json_mode': True,
        'key_field': 'gemini_key'
    },
}

#################################################

def call_llm(provider, prompt, max_tokens, timeout=120):
    """Send one prompt to an OpenAI-compatible provider. Returns (text, finish_reason)."""
    resp = requests.post(
        f"{provider['base_url']}/chat/completions",
        headers={'Authorization': f"Bearer {provider['api_key']}", 'Content-Type': 'application/json'},
        json={
            'model': provider['model'],
            'messages': [{'role': 'user', 'content': prompt + provider['suffix']}],
            'temperature': 0.2,
            'max_tokens': max_tokens,
            **provider['extra'],
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    choice = resp.json()['choices'][0]
    content = choice['message'].get('content') or ''
    content = re.sub(r'<think>.*?(</think>|$)', '', content, flags=re.S).strip()
    return content, choice.get('finish_reason')


def parse_json_reply(content):
    """Models sometimes wrap JSON in ```json fences or add a sentence; take the outer {...}."""
    start, end = content.find('{'), content.rfind('}')
    if start == -1 or end <= start:
        raise ValueError('no JSON object found')
    return json.loads(content[start:end + 1])





from .models import UserApiKeys

def available_summary_providers(user):
    keys = UserApiKeys.objects.filter(user=user).first()
    return [{
        'id': k,
        'label': v['label'],
        'key_field': v['key_field'],
        'has_key': bool(keys and getattr(keys, v['key_field'], '')),
    } for k, v in SUMMARY_PROVIDERS.items() if v['base_url']]


def get_provider(user, provider_id):
    """The provider with this user's own key, or None if they haven't saved one."""
    p = SUMMARY_PROVIDERS.get(provider_id)
    keys = UserApiKeys.objects.filter(user=user).first()
    key = getattr(keys, p['key_field'], '') if (p and keys) else ''
    return {**p, 'api_key': key} if key else None


# one row per key in the API keys window (Qwen and GPT-OSS share one key)
API_KEY_ROWS = [
    {'provider': 'qwen',   'field': 'netways_key', 'label': 'Qwen / GPT-OSS'},
    {'provider': 'gemini', 'field': 'gemini_key',  'label': 'Gemini'},
]

def api_key_rows(user):
    keys = UserApiKeys.objects.filter(user=user).first()
    return [{
        **r,
        'has_key': bool(keys and getattr(keys, r['field'], '')),
        'updated': getattr(keys, r['field'] + '_updated', None) if keys else None,
    } for r in API_KEY_ROWS]


@login_required
def save_api_keys(request):
    if request.method != 'POST':
        return JsonResponse({'success': False})
    provider = SUMMARY_PROVIDERS.get(request.POST.get('provider'))
    key = request.POST.get('key', '').strip()
    if not provider or not key:
        return JsonResponse({'success': False, 'error': 'Paste a key first.'})
    field = provider['key_field']
    now = timezone.now()
    keys, _ = UserApiKeys.objects.get_or_create(user=request.user)
    setattr(keys, field, key)
    setattr(keys, f'{field}_updated', now)
    keys.save()
    return JsonResponse({'success': True, 'saved_at': now.isoformat()})


@login_required
def delete_api_key(request):
    if request.method != 'POST':
        return JsonResponse({'success': False})
    provider = SUMMARY_PROVIDERS.get(request.POST.get('provider'))
    if not provider:
        return JsonResponse({'success': False, 'error': 'Unknown provider.'})
    field = provider['key_field']
    keys = UserApiKeys.objects.filter(user=request.user).first()
    if keys:
        setattr(keys, field, '')
        setattr(keys, f'{field}_updated', None)
        keys.save()
    return JsonResponse({'success': True})



### PaddleOCR (text box detection)
# PADDLE_DET_MODEL = os.environ.get('PADDLE_DET_MODEL', 'PP-OCRv5_server_det')
PADDLE_DET_MODEL = os.environ.get('PADDLE_DET_MODEL', 'PP-OCRv6_medium_det')
PADDLE_MIN_SCORE = 0.5   # ignore weak detections


@lru_cache(maxsize=1)
def load_paddle_detector():
    return TextDetection(model_name=PADDLE_DET_MODEL)


def segment_with_paddle(pil_image):
    """Plain PaddleOCR text detection: one editable box per detected text region."""
    detector = load_paddle_detector()
    img = cv2.cvtColor(np.array(pil_image), cv2.COLOR_RGB2BGR)   # Paddle expects BGR
    result = detector.predict(img)

    lines = []
    for res in result:
        polys = res['dt_polys']
        scores = res.get('dt_scores', [1.0] * len(polys))
        for poly, score in zip(polys, scores):
            if score < PADDLE_MIN_SCORE or len(poly) < 3:
                continue
            lines.append({
                'polygon': [[float(p[0]), float(p[1])] for p in poly],
                'baseline': [],          # Paddle gives boxes only, no baselines
            })
    return lines



@lru_cache(maxsize=1)
def load_doc_preprocessor():
    from paddleocr import DocPreprocessor   # PP-LCNet_x1_0_doc_ori + UVDoc
    return DocPreprocessor(use_doc_orientation_classify=True, use_doc_unwarping=True)


DOC_ORI_MIN_SCORE = 0.85   # only rotate when the model is at least 95% sure


@lru_cache(maxsize=1)
def load_doc_orientation():
    from paddleocr import DocImgOrientationClassification
    return DocImgOrientationClassification(model_name='PP-LCNet_x1_0_doc_ori')


def paddle_page_cleanup(img_bgr, orient, unwarp):
    """Turn the page upright and/or flatten it. Takes and returns a BGR image."""
    if orient:
        r = load_doc_orientation().predict(img_bgr)[0]
        label, score = r['label_names'][0], float(r['scores'][0])
        if label != '0' and score < DOC_ORI_MIN_SCORE:
            print(f"[paddle-cleanup] model guessed {label}° but only {score:.2f} sure, not rotating")
            orient = False
        else:
            print(f"[paddle-cleanup] rotating {label}° (score {score:.2f})")

    if not (orient or unwarp):
        return img_bgr
    res = load_doc_preprocessor().predict(
        img_bgr, use_doc_orientation_classify=orient, use_doc_unwarping=unwarp)[0]
    return np.ascontiguousarray(res['output_img'])



@lru_cache(maxsize=1)
def load_textline_classifier():
    from paddleocr import TextLineOrientationClassification
    return TextLineOrientationClassification(model_name=TEXTLINE_ORI_MODEL)


def fix_upside_down(crop):
    """Rotate a line crop (PIL RGB) by 180° if Paddle thinks it is upside down."""
    bgr = cv2.cvtColor(np.array(crop), cv2.COLOR_RGB2BGR)
    res = load_textline_classifier().predict(bgr)[0]
    if int(res['class_ids'][0]) == 1 and float(res['scores'][0]) >= TEXTLINE_FLIP_MIN_SCORE:
        return crop.rotate(180), True
    return crop, False

### shared pipeline helpers (used by the single-document views AND batch OCR)

DEFAULT_PREPROCESSING = {
    'doc_orient': False, 'unwarp': False,
    'gaussian': True, 'clahe': False, 'sauvola': False,
    'kernel_size': 201, 'sigma': 201, 'clip_limit': 2.0, 'tile_size': 8,
    'window_size': 25, 'k': 0.2,
}


def lock_document(image):
    """Freeze the (possibly cropped) original as the starting image for preprocessing."""
    image.original_image.open()
    image.locked_image.save(image.filename, image.original_image, save=False)


def apply_filters(img, s):
    """Run the selected preprocessing filters on a BGR image."""
    img = paddle_page_cleanup(img, s.get('doc_orient'), s.get('unwarp'))  
    if s.get('gaussian'):
        k = int(s['kernel_size']) | 1                      # kernel must be odd
        image_float = img.astype(np.float32)
        background = cv2.GaussianBlur(image_float, (k, k), sigmaX=s['sigma'])
        normalized = np.clip(image_float / background * 255, 0, 255).astype(np.uint8)
        img = cv2.GaussianBlur(normalized, (3, 3), 0)

    if s.get('clahe'):
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        clahe = cv2.createCLAHE(clipLimit=s['clip_limit'], tileGridSize=(s['tile_size'], s['tile_size']))
        img = cv2.cvtColor(clahe.apply(gray), cv2.COLOR_GRAY2BGR)

    if s.get('sauvola'):
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        thresh = threshold_sauvola(gray, window_size=int(s['window_size']) | 1, k=s['k'])
        binary = (gray > thresh).astype(np.uint8) * 255
        img = cv2.cvtColor(binary, cv2.COLOR_GRAY2BGR)

    return img


def preprocess_document(image, settings):
    """Apply filters to the locked image and store the result in `processed`."""
    image.locked_image.open()
    img = cv2.imdecode(np.frombuffer(image.locked_image.read(), np.uint8), cv2.IMREAD_COLOR)
    img = apply_filters(img, settings)
    _, buffer = cv2.imencode('.jpg', img)
    image.preprocessing_settings = settings
    image.processed.save(image.filename, ContentFile(buffer.tobytes()), save=False)


def load_page(image):
    """The image that segmentation and OCR work on: processed if it exists, else locked."""
    source_field = image.processed if image.processed else image.locked_image
    source_field.open()
    return Image.open(io.BytesIO(source_field.read())).convert('RGB')


@lru_cache(maxsize=1)
def load_kraken_model():
    # loaded once instead of on every click (matters a lot for batches)
    return vgsl.TorchVGSLModel.load_model(KRAKEN_MODEL_PATH)


def segment_page(pil_image, engine='kraken'):
    if engine == 'paddle':
        print(f"[paddle] model={PADDLE_DET_MODEL} "
              f"paddleocr={pkg_version('paddleocr')} "
              f"paddlepaddle={pkg_version('paddlepaddle')}")
        lines = segment_with_paddle(pil_image)
        print(f"[paddle] found {len(lines)} lines")
        for line in lines:
            line['source'] = 'paddle'
        return lines
    result = blla.segment(pil_image, model=load_kraken_model())
    return [{'polygon': l.boundary, 'baseline': l.baseline, 'source': 'kraken'} for l in result.lines]

### user login and logout
def login_view(request):
    if request.user.is_authenticated:
        return redirect('main_page')
    if request.method == 'POST':
        form = AuthenticationForm(data = request.POST)
        if form.is_valid():
            user = form.get_user()
            login(request, user)
            return redirect('main_page')
        
    else: 
        form = AuthenticationForm()
    return render(request, 'htr/login.html', {'form': form})
        

def logout_view(request):
    logout(request)
    return redirect('login')



### helpers for lemma and trie matching
@lru_cache(maxsize=1)
def load_trie_cached():
    trie_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '../models/lemma_trie.json')
    return load_trie(trie_path)

def get_graphemes(text):
    return re_regex.findall(r'\X', text)

def greedy_match_line(trie_root, text, min_len=2, max_len=30):
    graphemes = get_graphemes(text)
    i = 0
    matches = []
    while i < len(graphemes):
        node = trie_root
        longest = None
        for j in range(i, min(len(graphemes), i + max_len)):
            g = graphemes[j]
            for ch in g:
                if ch not in node.children:
                    node = None
                    break
                node = node.children[ch]
            if node is None:
                break
            if node.entries and (j + 1 - i) >= min_len:
                longest = (i, j + 1)
        if longest:
            matches.append(longest)
            i = longest[1]
        else:
            i += 1
    char_offsets = [0]
    for g in graphemes:
        char_offsets.append(char_offsets[-1] + len(g))
    return [(char_offsets[i], char_offsets[j]) for i, j in matches]

def get_matched_words(trie, text, min_len):
    spans = greedy_match_line(trie, text, min_len=min_len)
    seen = set()
    results = []
    for s, e in spans:
        word = text[s:e]
        if word not in seen:
            seen.add(word)
            # walk trie to get lemma
            node = trie
            for ch in word:
                if ch not in node.children:
                    node = None
                    break
                node = node.children[ch]
            lemma = node.entries[0]['lemma'] if node and node.entries else word
            results.append({'word': word, 'lemma': lemma})
    return results



##### upload image
@login_required
def upload_image(request, pk = None):
    form = ImageUploadForm()

    if request.method == 'POST':
        files = request.FILES.getlist('original_image')   # every selected file, not just the first
        created = []

        # run each file through the form on its own, so the usual validation still applies
        for f in files:
            one = ImageUploadForm(request.POST, MultiValueDict({'original_image': [f]}))
            if one.is_valid():
                instance = one.save(commit=False)
                instance.user = request.user
                instance.save()
                created.append(instance)
            else:
                form = one   # keep a failed form so its errors can be shown

        if created:
            return redirect('view_image', pk=created[0].pk)   # open the first uploaded page


    # if request.method == 'POST':
    #     form = ImageUploadForm(request.POST, request.FILES) # POST contains the form fields eg text, checkboxes adn FILES contains the uploaded files
    #     if form.is_valid(): # checks if valid, and if not, go to else and if yes, save it to the database and redirect to the preprocess page
    #         instance = form.save(commit=False)  # create an instance of the UploadedImage model but dont save it to the database yet
    #         instance.user = request.user
    #         instance.save()
    #         return redirect('view_image', pk=instance.pk)  
    # else:
    #     form = ImageUploadForm() # GET: someone just visited the page -- show empty form 

    ## show the old files::
    documents = UploadedImage.objects.filter(user = request.user).order_by('-uploaded_at')

    # for the selected image
    selected_doc = None
    if pk:
        selected_doc = get_object_or_404(UploadedImage, pk=pk, user=request.user) # get_object_or_404 = go to the database, find the document with that id, belonging to this user, if it does not exist, show a 404 error page

    if selected_doc and selected_doc.ocr_predictions:
        for pred in selected_doc.ocr_predictions:
            pred['char_conf_json'] = json.dumps(pred.get('char_conf', []))
            if 'matched_words_json' not in pred:
                pred['matched_words_json'] = json.dumps(
                    pred.get('matched_words', []), ensure_ascii=False
                )
    batches = (
        Batch.objects.filter(user=request.user)
        .annotate(doc_count=Count('documents'))
        .prefetch_related(Prefetch('documents', queryset=UploadedImage.objects.order_by('-uploaded_at')))
    )

    return render(request, 'htr/main_page.html', {
        'form': form, 'documents': documents, 'selected_doc': selected_doc,
        'summary_providers': available_summary_providers(request.user),
        'api_key_rows': api_key_rows(request.user),
        'batches': batches,
            
    })

    
## delete image
@login_required
def delete_image(request, pk):
    image = get_object_or_404(UploadedImage, pk=pk, user=request.user)
    image.delete()
    return redirect('main_page')



@login_required
def crop_image(request, pk):
    if request.method == 'POST':
        image = get_object_or_404(UploadedImage, pk=pk, user=request.user)
        cropped_file = request.FILES.get('cropped_image')
        if cropped_file:
            if not image.original_backup:
                image.original_image.open()
                image.original_backup.save(image.filename, image.original_image, save=False)

            image.original_image.save(image.filename, cropped_file, save=False)
            image.status = 'uploaded'
            image.save()
            return JsonResponse({'success': True, 'new_url': image.original_image.url, 'has_backup': True})
    return JsonResponse({'success': False})

@login_required
def reset_image(request, pk):
    if request.method == 'POST':
        image = get_object_or_404(UploadedImage, pk=pk, user=request.user)
        if image.original_backup:
            image.original_image.save(image.filename, image.original_backup, save=False)
            image.original_backup.delete(save=False)
            image.status = 'uploaded'
            image.save()
            return JsonResponse({'success': True, 'new_url': image.original_image.url})
    return JsonResponse({'success': False})


### preprocessing
@login_required
def advance_to_preprocessing(request, pk):
    if request.method == 'POST':
        image = get_object_or_404(UploadedImage, pk=pk, user=request.user)
        lock_document(image)
        image.status = 'preprocessed'
        image.save()
        return JsonResponse({'success': True})
    return JsonResponse({'success': False})

@login_required
def apply_preprocessing(request, pk):
    if request.method != "POST":
        return JsonResponse({'success': False})

    image = get_object_or_404(UploadedImage, pk=pk, user=request.user)

    settings = {
        'doc_orient': request.POST.get('doc_orient') == 'true',
        'unwarp': request.POST.get('unwarp') == 'true',
        'gaussian': request.POST.get('gaussian') == 'true',
        'clahe': request.POST.get('clahe') == 'true',
        'sauvola': request.POST.get('sauvola') == 'true',
        'kernel_size': int(request.POST.get('kernel_size', 201)) | 1,
        'sigma': int(request.POST.get('sigma', 201)),
        'clip_limit': float(request.POST.get('clip_limit', 2.0)),
        'tile_size': int(request.POST.get('tile_size', 8)),
        'window_size': int(request.POST.get('window_size', 25)) | 1,
        'k': float(request.POST.get('k', 0.2)),
    }

    # rotating / flattening changes the page shape → old lines no longer fit
    prev = image.preprocessing_settings or {}
    shape_changed = (bool(prev.get('doc_orient')) != settings['doc_orient']
                     or bool(prev.get('unwarp')) != settings['unwarp'])
    lines_cleared = False
    if shape_changed and image.line_coordinates:
        image.line_coordinates = []
        if image.ocr_predictions:
            image.ocr_stale = True
        lines_cleared = True

    # nothing ticked → back to the plain locked image
    if not any([settings['doc_orient'], settings['unwarp'],
                settings['gaussian'], settings['clahe'], settings['sauvola']]):
        image.preprocessing_settings = {}
        if image.processed:
            image.processed.delete(save=False)
        image.save()
        return JsonResponse({'success': True, 'new_url': image.locked_image.url,
                             'lines_cleared': lines_cleared})

    try:
        preprocess_document(image, settings)
    except Exception as e:
        import traceback; traceback.print_exc()
        return JsonResponse({'success': False, 'error': f'Preprocessing failed: {e}'})

    image.save()
    return JsonResponse({'success': True, 'new_url': image.processed.url,
                         'lines_cleared': lines_cleared})



@login_required
def advance_to_segmentation(request, pk):
    if request.method == 'POST':
        image = get_object_or_404(UploadedImage, pk=pk, user=request.user)
        image.status = 'segmented'
        image.save()
        return JsonResponse({'success': True})
    return JsonResponse({'success': False})





#### segmentation
@login_required
def run_segmentation(request, pk):
    if request.method != 'POST':
        return JsonResponse({'success': False})

    image = get_object_or_404(UploadedImage, pk=pk, user=request.user)
    pil_image = load_page(image)
    engine = request.POST.get('engine', 'kraken')

    try:
        lines = segment_page(pil_image, engine)
    except ImportError:
        return JsonResponse({'success': False, 'error': 'PaddleOCR is not installed on the server.'})
    except Exception as e:
        import traceback; traceback.print_exc()
        return JsonResponse({'success': False, 'error': f'Segmentation failed: {e}'})

    image.line_coordinates = lines
    if image.ocr_predictions:
        image.ocr_stale = True
    image.save()

    return JsonResponse({
        'success': True,
        'lines': lines,
        'page_width': pil_image.width,
        'page_height': pil_image.height,
    })




@login_required
def save_segmentation(request, pk):
    if request.method == 'POST':
        image = get_object_or_404(UploadedImage, pk=pk, user=request.user)
        data = json.loads(request.body)
        image.line_coordinates = data.get('lines', [])
        if image.ocr_predictions:
            image.ocr_stale = True
        image.save()
        return JsonResponse({'success': True})
    return JsonResponse({'success': False})



@login_required
def add_baseline_polygon(request, pk):
    if request.method == 'POST':
        image = get_object_or_404(UploadedImage, pk=pk, user=request.user)
        data = json.loads(request.body)
        baseline_points = data.get('baseline', [])

        if len(baseline_points) < 2:
            return JsonResponse({'success': False, 'error': 'Baseline needs at least 2 points.'})

        source_field = image.processed if image.processed else image.locked_image
        source_field.open()
        pil_image = Image.open(io.BytesIO(source_field.read())).convert('RGB')

        ##
        baseline_tuple = [tuple(p) for p in baseline_points]
        polygons = kraken_segmentation.calculate_polygonal_environment(pil_image, [baseline_tuple])

        polygon = polygons[0] if polygons and polygons[0] is not None else None
        if polygon is None:
            return JsonResponse({'success': False, 'error': 'Could not compute a polygon for this baseline. Please try drawing it closer to the text line.'})

        polygon_points = [[float(p[0]), float(p[1])] for p in polygon]

        return JsonResponse({
            'success': True,
            'polygon': polygon_points,
            'baseline': baseline_points,
        })

    return JsonResponse({'success': False})



@login_required
def back_to_preprocessing(request, pk):
    if request.method == 'POST':
        image = get_object_or_404(UploadedImage, pk=pk, user=request.user)
        image.status = 'preprocessed'
        image.save()
        return JsonResponse({'success': True})
    return JsonResponse({'success': False})



@login_required
def advance_to_ocr(request, pk):
    if request.method == 'POST':
        image = get_object_or_404(UploadedImage, pk=pk, user=request.user)
        image.status = 'ocr_done'
        image.save()
        return JsonResponse({'success': True})
    return JsonResponse({'success': False})




### OCR
@lru_cache(maxsize=1)
def load_ocr_model():
    # hf_token = os.environ.get("HF_TOKEN")
    model = VisionEncoderDecoderModel.from_pretrained(OCR_MODEL_PATH)
    tokenizer = PreTrainedTokenizerFast.from_pretrained(OCR_MODEL_PATH)
    processor = TrOCRProcessor.from_pretrained("microsoft/trocr-large-handwritten")
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model.to(device).eval()
    return model, tokenizer, processor, device

import re
DOT_REPLACEMENT = "\u2219" 
def clean_ocr_text(text):
    text = re.sub(r"[\u00AD\u200B\u200C\u200D]", "", text)
    return text.replace(".", DOT_REPLACEMENT)


def predict_line_with_confidence(pil_crop, topk=3):
    model, tokenizer, processor, device = load_ocr_model()
    pixel_values = processor(images=pil_crop.convert("RGB"), return_tensors="pt").pixel_values.to(device)

    with torch.inference_mode():
        out = model.generate(
            pixel_values,
            max_length=MAX_LEN,
            num_beams=NUM_BEAMS,
            do_sample=False,
            return_dict_in_generate=True,
            output_scores=True,
            use_cache=True,
            eos_token_id=tokenizer.eos_token_id,
        )

    seq = out.sequences[0]
    decoded_text = clean_ocr_text(tokenizer.decode(seq, skip_special_tokens=True))
    rows = []

    for step, (logits, tgt) in enumerate(zip(out.scores, seq[1:]), start=1):
        probs = torch.softmax(logits[0].float().cpu(), dim=-1)
        tgt_id = int(tgt.item())
        conf = float(probs[tgt_id].item())

        # p = np.clip(conf, 1e-6, 1 - 1e-6)
        # cal_conf = beta.predict_proba([[np.log(p), np.log(1 - p)]])[0, 1]

        tk_vals, tk_idx = torch.topk(probs, k=min(3, probs.shape[0]))
        tk_idx = tk_idx.tolist()
        tk_vals = tk_vals.tolist()

        alt_tokens = [clean_ocr_text(tokenizer.decode([i], skip_special_tokens=True)) for i in tk_idx]
        alt_probs  = tk_vals

        rows.append({
            "token":      alt_tokens[0],
            "confidence": alt_probs[0],
            "alt_tokens": "|".join(alt_tokens),
            "alt_probs":  "|".join([f"{p:.6f}" for p in alt_probs]),
        })

    df_tok = pd.DataFrame(rows)
    highlighted_html = highlight_tokens_with_tooltips(decoded_text, df_tok)
    line_conf = float(np.mean([r["confidence"] for r in rows])) if rows else 0.0

    # which characters of the final text each token produced, with its confidence
    gen_ids = seq[1:].tolist()
    char_conf = []
    prev_len = 0
    pending = 1.0
    pending_alts = None
    for k, r in enumerate(rows):
        if r["confidence"] <= pending:
            pending = r["confidence"]
            pending_alts = [
                r["alt_tokens"].split("|"),
                [round(float(p), 4) for p in r["alt_probs"].split("|")],
            ]
        prefix = clean_ocr_text(tokenizer.decode(gen_ids[:k + 1], skip_special_tokens=True)).rstrip("\ufffd")
        cur_len = len(prefix)
        if cur_len > prev_len:
            char_conf.append([prev_len, cur_len, round(pending, 4), pending_alts])
            prev_len = cur_len
            pending = 1.0
            pending_alts = None

    return decoded_text, highlighted_html, line_conf, char_conf



### OCR helpers
def is_vertical_line(line):
    baseline = line.get('baseline', [])
    if len(baseline) < 2:
        polygon = line.get('polygon', [])
        if len(polygon) < 2:
            return False
        xs = [p[0] for p in polygon]
        ys = [p[1] for p in polygon]
        return (max(ys) - min(ys)) > (max(xs) - min(xs))
    x1, y1 = baseline[0]
    x2, y2 = baseline[-1]
    return abs(y2 - y1) > abs(x2 - x1)


def line_sort_key(line):
    polygon = line.get('polygon', [])
    xs = [p[0] for p in polygon] if polygon else [0]
    ys = [p[1] for p in polygon] if polygon else [0]
    if is_vertical_line(line):
        return (1, min(xs), min(ys))
    return (0, round(min(ys) / Y_TOLERANCE), min(xs))


def ocr_page(image, pil_image, start=0, end=None):
    """Transcribe the page's lines in reading order (or only lines start..end of that order)."""
    trie = load_trie_cached()
    lines = image.line_coordinates or []
    sorted_lines = sorted(enumerate(lines), key=lambda item: line_sort_key(item[1]))[start:end]

    predictions = []
    for original_idx, line in sorted_lines:
        polygon = line.get('polygon', [])
        if len(polygon) < 3:
            continue

        pts = [(int(p[0]), int(p[1])) for p in polygon]
        mask = Image.new('L', pil_image.size, 0)
        ImageDraw.Draw(mask).polygon(pts, outline=1, fill=255)
        seg_img = Image.new('RGB', pil_image.size, (255, 255, 255))
        seg_img.paste(pil_image, mask=mask)

        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        crop = seg_img.crop((
            max(0, min(xs)), max(0, min(ys)),
            min(pil_image.width, max(xs)), min(pil_image.height, max(ys)),
        ))

        text, html, line_conf, char_conf = predict_line_with_confidence(crop)
        matched_words = get_matched_words(trie, text, min_len=TRIE_MIN_LEN)

        predictions.append({
            'line_index': original_idx, 'text': text, 'html': html,
            'confidence': round(line_conf, 4), 'char_conf': char_conf,
            'matched_words': matched_words,
            'matched_words_json': json.dumps(matched_words, ensure_ascii=False),
        })
    return predictions


def save_ocr_results(image, predictions):
    image.ocr_predictions = predictions
    image.ocr_stale = False
    image.ai_summary = ''
    image.ai_explanation = {}
    image.ai_outputs = {}


def ocr_chunk(image, start):
    """OCR the next OCR_CHUNK lines of a page (in reading order), starting at `start`.
    Results are collected in image.ocr_partial; after the last chunk they replace the
    page's transcription. Returns (done, total, finished)."""
    total = len(image.line_coordinates or [])
    end = min(start + OCR_CHUNK, total)

    part = image.ocr_partial if isinstance(image.ocr_partial, dict) else {}
    if start == 0:
        part = {'next': 0, 'preds': []}
    elif part.get('next') != start:
        # another run (e.g. a stopped one) wrote to this page in between
        raise ValueError('This page was changed by another run. Please run OCR again.')

    part['preds'] = part.get('preds', []) + ocr_page(image, load_page(image), start, end)
    part['next'] = end

    finished = end >= total
    if finished:
        save_ocr_results(image, part['preds'])
        image.status = 'ocr_done'
        part = {}
    image.ocr_partial = part
    image.save()
    return end, total, finished

@login_required
def run_ocr(request, pk):
    if request.method != 'POST':
        return JsonResponse({'success': False})
    image = get_object_or_404(UploadedImage, pk=pk, user=request.user)
    predictions = ocr_page(image, load_page(image))
    save_ocr_results(image, predictions)
    image.save()
    return JsonResponse({'success': True, 'predictions': predictions})


@login_required
def run_ocr_step(request, pk):
    """Single-page OCR, a few lines per request so the page can show progress."""
    if request.method != 'POST':
        return JsonResponse({'success': False})

    image = get_object_or_404(UploadedImage, pk=pk, user=request.user)
    if not image.line_coordinates:
        return JsonResponse({'success': False,
                             'error': 'There are no lines to transcribe. Go back to segmentation first.'})

    try:
        start = max(0, int(json.loads(request.body or '{}').get('start', 0)))
    except (ValueError, TypeError, AttributeError):
        start = 0

    try:
        done, total, finished = ocr_chunk(image, start)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)})
    except Exception as e:
        import traceback; traceback.print_exc()
        return JsonResponse({'success': False, 'error': f'OCR failed: {e}'})

    data = {'success': True, 'done': done, 'total': total, 'finished': finished}
    if finished:
        data['predictions'] = image.ocr_predictions   # same data the old Run OCR returned
    return JsonResponse(data)


OCR_CHUNK = 1   # lines per request: smaller = smoother progress, larger = a bit faster overall


@login_required
def batch_step(request, batch_id, doc_id):
    """Run ONE step for one page of a batch: 'prepare', 'segment' or 'ocr'."""
    if request.method != 'POST':
        return JsonResponse({'success': False})

    batch = get_object_or_404(Batch, pk=batch_id, user=request.user)
    image = get_object_or_404(batch.documents, pk=doc_id, user=request.user)

    try:
        opts = json.loads(request.body or '{}')
    except ValueError:
        opts = {}
    step = opts.get('step')

    try:
        # 1. lock + preprocess pages that are still at "uploaded"
        if step == 'prepare':
            if (opts.get('skip_done', True) and not opts.get('redetect')
                    and image.ocr_predictions and not image.ocr_stale):
                return JsonResponse({'success': True, 'skipped': True})
            did = False
            if image.status == 'uploaded' or not image.locked_image:
                lock_document(image)
                if opts.get('preprocess', True):
                    preprocess_document(image, DEFAULT_PREPROCESSING)
                image.status = 'preprocessed'
                image.save()
                did = True
            return JsonResponse({'success': True, 'skipped': False, 'did': did})

        # 2. detect lines, unless the page already has (possibly hand-corrected) lines
        if step == 'segment':
            did = False
            if opts.get('redetect') or not image.line_coordinates:
                image.line_coordinates = segment_page(load_page(image), opts.get('engine', 'kraken'))
                if image.ocr_predictions:
                    image.ocr_stale = True
                image.status = 'segmented'
                image.save()
                did = True
            total = len(image.line_coordinates or [])
            if not total:
                return JsonResponse({'success': False, 'error': 'No text lines were found on this page.'})
            return JsonResponse({'success': True, 'did': did, 'total': total})

        # 3. OCR a few lines; the results are collected in ocr_partial until the page is finished
        # 3. OCR a few lines; the page's transcription is only replaced after the last chunk
        if step == 'ocr':
            start = max(0, int(opts.get('start', 0)))
            done, total, finished = ocr_chunk(image, start)
            return JsonResponse({
                'success': True, 'done': done, 'total': total, 'finished': finished,
                'lines': len(image.ocr_predictions) if finished else None,
            })

    except ImportError:
        return JsonResponse({'success': False, 'error': 'PaddleOCR is not installed on the server.'})
    except Exception as e:
        import traceback; traceback.print_exc()
        return JsonResponse({'success': False, 'error': str(e)[:200]})

    return JsonResponse({'success': False, 'error': 'Unknown step.'})

# @lru_cache(maxsize=1)
# def load_beta_calibrator():
#     base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
#     path = os.path.join(base_dir, 'beta_calibrator.joblib')
#     return joblib.load(path)



def html_escape(s):
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#x27;")
    )


def highlight_tokens_with_tooltips(line_text, df_tok):
    parts = []

    for _, row in df_tok.iterrows():
        token = row.get("token", "")
        if not token:
            continue

        conf = row.get("confidence", 0.0)

        if conf >= 0.80:
            conf_cls = "conf-green"
        elif conf >= 0.60:
            conf_cls = "conf-yellow"
        elif conf >= 0.40:
            conf_cls = "conf-orange"
        else:
            conf_cls = "conf-red"

        alt_toks = row.get("alt_tokens", "").split("|")
        alt_probs = row.get("alt_probs", "").split("|")

        tooltip_lines = []
        for t, p_str in zip(alt_toks, alt_probs):
            try:
                prob = float(p_str)
            except ValueError:
                prob = 0.0
            tooltip_lines.append(f"{html_escape(t) or '∅'}: {prob:.3f}")

        tooltip = html_escape("\n".join(tooltip_lines))
        parts.append(f"<span class='ocr-token {conf_cls}' data-tooltip='{tooltip}'>{html_escape(token)}</span>")
    return "".join(parts)


@login_required
def download_ocr_text(request, pk):
    image = get_object_or_404(UploadedImage, pk=pk, user=request.user)
    predictions = image.ocr_predictions or []

    lines = [p.get('text', '') for p in predictions]
    content = "\n".join(lines)

    response = HttpResponse(content, content_type='text/plain; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{image.filename}_predictions.txt"'
    return response



@login_required
def edit_ocr(request, pk):
    if request.method == 'POST':
        image = get_object_or_404(UploadedImage, pk=pk, user=request.user)
        data = json.loads(request.body)
        updated = data.get('predictions', [])
        predictions = image.ocr_predictions or []
        updated_map = {p['line_index']: p['text'] for p in updated}

        changed = False
        for pred in predictions:
            if pred['line_index'] in updated_map:
                new_text = updated_map[pred['line_index']]
                if new_text != pred.get('text', ''):
                    changed = True
                if 'original_text' not in pred:
                    pred['original_text'] = pred.get('text', '')
                pred['text'] = new_text

        image.ocr_predictions = predictions

        # AI results were made from the old text → mark them as outdated
        if changed and image.ai_outputs:
            for out in image.ai_outputs.values():
                if out.get('summary'):
                    out['summary_stale'] = True
                if out.get('explanation'):
                    out['explanation_stale'] = True

        image.save()
        return JsonResponse({'success': True, 'changed': changed})
    return JsonResponse({'success': False})


@login_required
def summarize_transcription(request, pk):
    if request.method != 'POST':
        return JsonResponse({'success': False})

    image = get_object_or_404(UploadedImage, pk=pk, user=request.user)

    provider_id = request.POST.get('provider', 'qwen')
    provider = get_provider(request.user, provider_id)
    if not provider:
        return JsonResponse({'success': False, 'error': 'Add your API key first (click API key).'})

    lines = [p.get('text', '').strip() for p in (image.ocr_predictions or [])]
    lines = [l for l in lines if l]
    if not lines:
        return JsonResponse({'success': False, 'error': 'There is no transcription to summarize yet.'})
    text = "\n".join(lines)[:6000]

    try:
        resp = requests.post(
            f"{provider['base_url']}/chat/completions",
            headers={'Authorization': f"Bearer {provider['api_key']}", 'Content-Type': 'application/json'},
            json={
                'model': provider['model'],
                'messages': [{'role': 'user', 'content': SUMMARY_PROMPT.format(text=text) + provider['suffix']}],
                'temperature': 0.3,
                'max_tokens': 6000,   # Gemini 2.5+ counts its thinking tokens here too
                **provider['extra'],
            },
            timeout=90,
        )
        resp.raise_for_status()
        choice = resp.json()['choices'][0]
        content = choice['message'].get('content') or ''
        finish_reason = choice.get('finish_reason')
    except requests.HTTPError as e:
        detail = e.response.text[:300] if e.response is not None else ''
        return JsonResponse({'success': False, 'error': f"{provider['label']} error: {e} {detail}"})
    except requests.RequestException as e:
        return JsonResponse({'success': False, 'error': f"{provider['label']} service error: {e}"})
    except (KeyError, IndexError, ValueError):
        return JsonResponse({'success': False, 'error': f"Unexpected answer from {provider['label']}."})
    except Exception as e:
        import traceback; traceback.print_exc()
        return JsonResponse({'success': False, 'error': f"{provider['label']} failed: {e}"})


    summary = re.sub(r'<think>.*?(</think>|$)', '', content, flags=re.S).strip()
    summary = re.sub(r'\*\*(.+?)\*\*', r'\1', summary)          # drop **bold** markers
    summary = re.sub(r'\s+(?=\d\.\s)', '\n', summary)            # put "2. " and "3. " on new lines
    if not summary:
        msg = 'The model ran out of tokens before writing a summary.' if finish_reason == 'length' \
              else 'The model returned an empty summary.'
        return JsonResponse({'success': False, 'error': msg})

    outputs = image.ai_outputs or {}
    entry = outputs.setdefault(provider_id, {})
    entry['summary'] = summary
    entry['summary_stale'] = False
    image.ai_outputs = outputs
    image.save()
    return JsonResponse({'success': True, 'summary': summary, 'provider': provider_id})


@login_required
def back_to_segmentation(request, pk):
    if request.method == 'POST':
        image = get_object_or_404(UploadedImage, pk=pk, user=request.user)
        image.status = 'segmented'
        image.save()
        return JsonResponse({'success': True})
    return JsonResponse({'success': False})




@login_required
def explain_transcription(request, pk):
    if request.method != 'POST':
        return JsonResponse({'success': False})

    image = get_object_or_404(UploadedImage, pk=pk, user=request.user)

    provider_id = request.POST.get('provider', 'qwen')
    provider = get_provider(request.user, provider_id)
    if not provider:
        return JsonResponse({'success': False, 'error': 'Add your API key at the bottom of the sidebar first.'})

    preds = image.ocr_predictions or []
    if not any(p.get('text', '').strip() for p in preds):
        return JsonResponse({'success': False, 'error': 'There is no transcription to explain yet.'})

    # same numbering as the rows on screen (1, 2, 3, ...)
    numbered = "\n".join(f"L{i}: {p.get('text', '').strip()}" for i, p in enumerate(preds, 1))

    try:
        content, finish_reason = call_llm(provider, EXPLAIN_PROMPT.format(text=numbered[:8000]), max_tokens=6000)
    except requests.HTTPError as e:
        detail = e.response.text[:300] if e.response is not None else ''
        return JsonResponse({'success': False, 'error': f"{provider['label']} error: {e} {detail}"})
    except requests.RequestException as e:
        return JsonResponse({'success': False, 'error': f"{provider['label']} service error: {e}"})
    except (KeyError, IndexError, ValueError):
        return JsonResponse({'success': False, 'error': f"Unexpected answer from {provider['label']}."})
    except Exception as e:
        import traceback; traceback.print_exc()
        return JsonResponse({'success': False, 'error': f"{provider['label']} failed: {e}"})

    try:
        raw_segments = parse_json_reply(content)['segments']
    except (ValueError, KeyError, TypeError):
        msg = ('The model ran out of tokens before finishing.' if finish_reason == 'length'
               else 'The model did not return a readable answer. Please try again.')
        return JsonResponse({'success': False, 'error': msg})

    segments = []
    used = set()                                   # each line belongs to one segment only
    for s in raw_segments:
        nums = []
        for x in s.get('lines', []):
            try:
                n = int(x)
            except (TypeError, ValueError):
                continue
            if 1 <= n <= len(preds) and n not in used:
                nums.append(n)
        if not nums:
            continue
        used.update(nums)

        segments.append({
            'lines': nums,
            'line_indices': [preds[n - 1]['line_index'] for n in nums],
            'reading': ''.join(preds[n - 1].get('text', '').strip() for n in nums),
            'translation': str(s.get('translation', '')).strip(),
            'note': str(s.get('note', '')).strip(),
        })


    if not segments:
        return JsonResponse({'success': False, 'error': 'The model returned an empty explanation.'})

    outputs = image.ai_outputs or {}
    entry = outputs.setdefault(provider_id, {})
    entry['explanation'] = {'segments': segments}
    entry['explanation_stale'] = False
    image.ai_outputs = outputs
    image.save()

    return JsonResponse({'success': True, 'segments': segments, 'provider': provider_id})



@login_required
def create_batch(request):
    if request.method != 'POST':
        return JsonResponse({'success': False})

    try:
        data = json.loads(request.body)
    except ValueError:
        return JsonResponse({'success': False, 'error': 'Invalid request.'})

    name = (data.get('name') or '').strip()
    ids = data.get('document_ids') or []

    if not name:
        return JsonResponse({'success': False, 'error': 'Please give the batch a name.'})

    # only the user's own documents can go into a batch
    docs = UploadedImage.objects.filter(user=request.user, pk__in=ids)
    if not docs.exists():
        return JsonResponse({'success': False, 'error': 'Select at least one document.'})

    batch = Batch.objects.create(user=request.user, name=name[:200])
    batch.documents.set(docs)

    return JsonResponse({
        'success': True,
        'batch': {'id': batch.id, 'name': batch.name, 'count': docs.count()},
    })


@login_required
def delete_batch(request, batch_id):
    """Delete a batch. The documents in it are NOT deleted, only the grouping."""
    if request.method != 'POST':
        return JsonResponse({'success': False})
    batch = get_object_or_404(Batch, pk=batch_id, user=request.user)
    batch.delete()
    return JsonResponse({'success': True})