import os, re, uuid, json, qrcode, socket, openpyxl, zipfile, hashlib, requests as http_req
from unicodedata import normalize
import boto3
from datetime import datetime, timedelta
from io import BytesIO
from PIL import Image, ImageDraw, ImageFilter
from functools import wraps
from flask import (Flask, render_template, render_template_string, request, redirect,
                   url_for, session, flash, send_file, abort, jsonify, get_flashed_messages)
from flask_sqlalchemy import SQLAlchemy
from flask_socketio import SocketIO, emit, join_room, leave_room
from sqlalchemy import text
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from urllib.parse import quote, unquote, urlparse, urlunparse
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__)
# Vercel/proxy arkasında doğru https ve alan adı (QR bağlantıları için şart)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'dev-secret-change-in-prod')

# Canlıda Supabase PostgreSQL, local'de SQLite
_db_url = os.environ.get('DATABASE_URL', 'sqlite:///saas.db')
if _db_url.startswith('postgres://'):
    _db_url = _db_url.replace('postgres://', 'postgresql://', 1)
app.config['SQLALCHEMY_DATABASE_URI'] = _db_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
# Serverless'ta kopan bağlantılara karşı: kullanmadan önce ping + kısa ömür
_engine_opts = {'pool_pre_ping': True}
if not _db_url.startswith('sqlite'):
    _engine_opts['pool_recycle'] = 280
    if os.environ.get('VERCEL'):
        _engine_opts.update({'pool_size': 1, 'max_overflow': 2})
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = _engine_opts
if os.environ.get('VERCEL') and app.config['SECRET_KEY'] == 'dev-secret-change-in-prod':
    print('UYARI: SECRET_KEY env değişkeni tanımlı değil! Oturumlar güvensiz.')
app.config['UPLOAD_FOLDER']                  = 'static/uploads'
app.config['MAX_CONTENT_LENGTH']             = 16 * 1024 * 1024

# SocketIO başlat
socketio = SocketIO(app, cors_allowed_origins="*")

ALLOWED_EXT = {'png', 'jpg', 'jpeg', 'jfif', 'webp', 'gif'}
SUPPORTED_LANGS = {'tr', 'en', 'ar', 'de', 'fr', 'ru', 'zh', 'it'}
STANDARD_ALLERGENS = [
    ('Gluten', '🌾 Gluten'),
    ('Süt/Laktoz', '🥛 Süt/Laktoz'),
    ('Yumurta', '🥚 Yumurta'),
    ('Balık', '🐟 Balık'),
    ('Yer Fıstığı', '🥜 Yer Fıstığı'),
    ('Sert Kabuklu Meyveler', '🌰 Sert Kabuklu Meyveler'),
    ('Kabuklular', '🦐 Kabuklular'),
    ('Soya', '🫘 Soya'),
    ('Kereviz', '🌿 Kereviz'),
    ('Hardal', '🟡 Hardal'),
    ('Susam', '🌱 Susam'),
    ('Sülfitler', '⚗️ Sülfitler'),
    ('Acı Bakla', '🫛 Acı Bakla'),
    ('Yumuşakçalar', '🐚 Yumuşakçalar'),
]
db = SQLAlchemy(app)

# Cloudflare R2 ayarları (canlıda env variable, local'de boş kalır)
R2_ACCESS_KEY  = os.environ.get('R2_ACCESS_KEY')
R2_SECRET_KEY  = os.environ.get('R2_SECRET_KEY')
R2_ENDPOINT    = os.environ.get('R2_ENDPOINT')
R2_BUCKET      = os.environ.get('R2_BUCKET_NAME', 'qrmenu')
R2_PUBLIC_URL  = os.environ.get('R2_PUBLIC_URL', '')

# Supabase Storage ayarları (Vercel'de env variable)
SUPABASE_URL            = os.environ.get('SUPABASE_URL', '').rstrip('/')
SUPABASE_SERVICE_ROLE_KEY = os.environ.get('SUPABASE_SERVICE_ROLE_KEY', '')
SUPABASE_STORAGE_BUCKET = os.environ.get('SUPABASE_STORAGE_BUCKET', 'uploads')
IS_VERCEL               = bool(os.environ.get('VERCEL'))
# QR/menü bağlantıları için kalıcı alan adı, ör. https://menu.netronteknoloji.com (sonunda / olmasın)
PUBLIC_BASE_URL         = os.environ.get('PUBLIC_BASE_URL', '').strip().rstrip('/')


def upload_to_supabase(file_obj, object_path, content_type='image/jpeg'):
    """Dosyayı Supabase Storage'a yükler, public URL döndürür.
    Başarısızlıkta Exception fırlatır."""
    clean_path = str(object_path).strip('/')
    quoted_path = quote(clean_path, safe='/')

    # Dosya içeriğini bytes olarak al
    if hasattr(file_obj, 'seek'):
        try:
            file_obj.seek(0)
        except Exception:
            pass
    data = file_obj.read()

    upload_url = f'{SUPABASE_URL}/storage/v1/object/{SUPABASE_STORAGE_BUCKET}/{quoted_path}'
    headers = {
        'Authorization': f'Bearer {SUPABASE_SERVICE_ROLE_KEY}',
        'apikey': SUPABASE_SERVICE_ROLE_KEY,
        'Content-Type': content_type,
        'x-upsert': 'true',
    }
    resp = http_req.post(upload_url, headers=headers, data=data, timeout=30)
    if resp.status_code not in (200, 201):
        raise RuntimeError(f'Supabase upload hatası ({resp.status_code}): {resp.text[:300]}')

    return f'{SUPABASE_URL}/storage/v1/object/public/{SUPABASE_STORAGE_BUCKET}/{quoted_path}'

# Jinja2 global: şablonlarda {{ now() }} kullanımı için
def _now(): return datetime.now()
app.jinja_env.globals['now'] = _now

# Dinamik veri yönetimi için yardımcı fonksiyonlar
def get_menu_data(tenant_slug):
    """Merkezi menü verisi yapısı - tüm dillerdeki verileri içerir"""
    from flask import current_app
    
    # Tenant bilgileri
    tenant = Tenant.query.filter_by(slug=tenant_slug).first()
    if not tenant:
        return {}
    
    # Kategorileri ve ürünleri getir
    kategoriler = Kategori.query.filter_by(tenant_id=tenant.id, durum=True).order_by(Kategori.sira, Kategori.id.desc()).all()
    
    menu_data = {
        'tenant': {
            'id': tenant.id,
            'slug': tenant.slug,
            'restoran_adi': tenant.restoran_adi,
            'restoran_adi_en': tenant.restoran_adi_en or tenant.restoran_adi,
            'logo': tenant.logo,
            'banner': tenant.banner,
            'whatsapp': tenant.whatsapp,
            'instagram': tenant.instagram,
            'konum_url': tenant.konum_url,
            'wifi_sifresi': tenant.wifi_sifresi,
            'splash_text': tenant.splash_text,
            'acilis_saati': tenant.acilis_saati,
            'kapanis_saati': tenant.kapanis_saati,
            'tema': tenant.tema,
            'son_fiyat_guncelleme': tenant.son_fiyat_guncelleme,
            'menu_modu': tenant.menu_modu or 'klasik'
        },
        'categories': [],
        'products': [],
        'builder_groups': []
    }
    
    # Kategorileri ekle
    for kat in kategoriler:
        urunler = Urun.query.filter_by(kategori_id=kat.id, durum=True).order_by(Urun.sira, Urun.id.desc()).all()
        
        category_data = {
            'id': kat.id,
            'isim': kat.isim,
            'isim_en': kat.isim_en or kat.isim,  # Fallback: TR
            'resim': kat.resim,
            'banner': kat.banner,
            'products': []
        }
        
        # Ürünleri ekle
        for urun in urunler:
            product_data = product_to_dict(urun)
            category_data['products'].append(product_data)
        
        menu_data['categories'].append(category_data)
        menu_data['products'].extend(category_data['products'])
    
    # Builder gruplarını ekle
    builder_gruplar = BuilderGrup.query.filter_by(tenant_id=tenant.id, durum=True).order_by(BuilderGrup.sira).all()
    for grup in builder_gruplar:
        secenekler = BuilderSecenek.query.filter_by(grup_id=grup.id, durum=True).order_by(BuilderSecenek.sira).all()
        
        grup_data = {
            'id': grup.id,
            'isim': grup.isim,
            'isim_en': grup.isim_en or grup.isim,
            'aciklama': grup.aciklama,
            'ikon': grup.ikon,
            'sira': grup.sira,
            'zorunlu': grup.zorunlu,
            'min_secim': grup.min_secim,
            'max_secim': grup.max_secim,
            'secim_tipi': grup.secim_tipi,
            'Gorsel_goster': grup.Gorsel_goster,
            'fiyat_goster': grup.fiyat_goster,
            'urun_id': grup.urun_id,
            'secenekler': []
        }
        
        for secenek in secenekler:
            secenek_data = {
                'id': secenek.id,
                'ad': secenek.ad,
                'ad_en': secenek.ad_en or secenek.ad,
                'fiyat_farki': secenek.fiyat_farki,
                'resim': secenek.resim,
                'varsayilan': secenek.varsayilan,
                'sira': secenek.sira
            }
            grup_data['secenekler'].append(secenek_data)
        
        menu_data['builder_groups'].append(grup_data)
    
    return menu_data

def product_builder_groups(product_id, product_type, groups):
    if product_type != 'builder':
        return []
    return [
        group for group in groups
        if group['secenekler'] and group['urun_id'] in (None, product_id)
    ]


def get_translation(text_dict, lang='tr'):
    """Otomatik çeviri fonksiyonu - fallback sistemi ile"""
    if not isinstance(text_dict, dict):
        return text_dict
    
    # Dil önceliği: istenen dil > İngilizce > Türkçe (varsayılan)
    priority_order = [lang, 'en', 'tr']
    
    for lang_code in priority_order:
        if lang_code in text_dict and text_dict[lang_code] and text_dict[lang_code].strip():
            return text_dict[lang_code]
    
    # Hiçbir dilde metin yoksa boş string dön
    return ""

# Jinja2 template filtreleri
@app.template_filter('translate')
def translate_filter(text_dict, lang='tr'):
    return get_translation(text_dict, lang)

@app.template_filter('format_price')
def format_price_filter(price):
    return f"{price:.2f} TL"


# ══════════════════════════════════════════════
#  MODELLER
# ══════════════════════════════════════════════

class Tenant(db.Model):
    id              = db.Column(db.Integer, primary_key=True)
    slug            = db.Column(db.String(60), unique=True, nullable=False)
    restoran_adi    = db.Column(db.String(120), default='Yeni Restoran')
    restoran_adi_en = db.Column(db.String(120), default='')
    logo            = db.Column(db.String(255), default='')
    banner          = db.Column(db.String(255), default='')
    whatsapp        = db.Column(db.String(60),  default='')
    instagram       = db.Column(db.String(160), default='')
    konum_url       = db.Column(db.String(255), default='')
    wifi_sifresi    = db.Column(db.String(100), default='')
    splash_text     = db.Column(db.String(200), default='Lezzet menümüze hoş geldiniz')
    aktif           = db.Column(db.Boolean, default=True)
    paket           = db.Column(db.String(20), default='temel')
    created_at      = db.Column(db.DateTime, default=db.func.now())
    view_count      = db.Column(db.Integer, default=0)
    lisans_bitis    = db.Column(db.DateTime, nullable=True)
    restoran_kodu   = db.Column(db.String(20), unique=True, nullable=True)  # QRM-0001
    musteri_id      = db.Column(db.Integer, db.ForeignKey('musteri.id'), nullable=True)
    referrer_id     = db.Column(db.Integer, nullable=True)
    tema            = db.Column(db.String(20), default='amber')
    menu_gorunum    = db.Column(db.String(10), default='liste')  # liste / grid
    menu_modu       = db.Column(db.String(10), default='klasik')  # klasik / builder
    white_mod       = db.Column(db.Boolean, default=False)  # True = beyaz tema
    aktif_diller    = db.Column(db.String(60), default='tr,en')  # virgülle ayrılmış: tr,en,it,ru vs.
    kdv_dahil       = db.Column(db.Boolean, default=True)  # "Fiyatlara KDV dahildir" notu
    acilis_saati    = db.Column(db.String(5), default='10:00')
    kapanis_saati   = db.Column(db.String(5), default='23:30')
    son_fiyat_guncelleme = db.Column(db.DateTime, nullable=True)
    service_fee_percentage = db.Column(db.Float, default=0)
    # Lisans (tenant seviyesinde)
    lisans_tipi     = db.Column(db.String(20), default='yillik')
    odeme_tipi      = db.Column(db.String(20), default='nakit')
    ucret           = db.Column(db.Float, default=0)
    odendi_mi       = db.Column(db.Boolean, default=False)
    sozlesme_tarihi = db.Column(db.DateTime, nullable=True)
    son_iletisim    = db.Column(db.DateTime, nullable=True)
    iletisim_notu   = db.Column(db.Text, default='')
    kategoriler     = db.relationship('Kategori',  backref='tenant', lazy=True, cascade='all, delete-orphan')
    urunler         = db.relationship('Urun',       backref='tenant', lazy=True, cascade='all, delete-orphan')
    qrcodes         = db.relationship('QRCodeItem', backref='tenant', lazy=True, cascade='all, delete-orphan')
    kullanicilar    = db.relationship('Kullanici',  backref='tenant', lazy=True, cascade='all, delete-orphan')


class Kullanici(db.Model):
    id            = db.Column(db.Integer, primary_key=True)
    tenant_id     = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False)
    username      = db.Column(db.String(60), nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    is_superuser  = db.Column(db.Boolean, default=False)
    __table_args__ = (db.UniqueConstraint('tenant_id', 'username'),)

    def set_password(self, pw):  self.password_hash = generate_password_hash(pw)
    def check_password(self, pw): return check_password_hash(self.password_hash, pw)


class SuperAdmin(db.Model):
    id               = db.Column(db.Integer, primary_key=True)
    username         = db.Column(db.String(60), unique=True, nullable=False)
    password_hash    = db.Column(db.String(255), nullable=False)
    email            = db.Column(db.String(120), default='')
    security_question = db.Column(db.String(255), default='')
    security_answer   = db.Column(db.String(255), default='')

    def set_password(self, pw):  self.password_hash = generate_password_hash(pw)
    def check_password(self, pw): return check_password_hash(self.password_hash, pw)


class Kategori(db.Model):
    id        = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False)
    isim      = db.Column(db.String(80), nullable=False)
    isim_en   = db.Column(db.String(80), default='')
    aciklama  = db.Column(db.String(255), default='')
    aciklama_en = db.Column(db.String(255), default='')
    ikon      = db.Column(db.String(50), default='')
    resim     = db.Column(db.String(255), default='')
    banner    = db.Column(db.String(255), default='')
    durum     = db.Column(db.Boolean, default=True)
    sira      = db.Column(db.Integer, default=0)
    urunler   = db.relationship('Urun', backref='kategori', lazy=True, cascade='all, delete-orphan')


class Urun(db.Model):
    id              = db.Column(db.Integer, primary_key=True)
    tenant_id       = db.Column(db.Integer, db.ForeignKey('tenant.id'),   nullable=False)
    kategori_id     = db.Column(db.Integer, db.ForeignKey('kategori.id'), nullable=False)
    isim            = db.Column(db.String(120), nullable=False)
    isim_en         = db.Column(db.String(120), default='')
    isim_ru         = db.Column(db.String(120), default='')
    isim_it         = db.Column(db.String(120), default='')
    isim_de         = db.Column(db.String(120), default='')
    isim_fr         = db.Column(db.String(120), default='')
    fiyat           = db.Column(db.Float, default=0)
    aciklama        = db.Column(db.Text, default='')
    aciklama_en     = db.Column(db.Text, default='')
    aciklama_ru     = db.Column(db.Text, default='')
    aciklama_it     = db.Column(db.Text, default='')
    aciklama_de     = db.Column(db.Text, default='')
    aciklama_fr     = db.Column(db.Text, default='')
    resim           = db.Column(db.String(255), default='')
    durum           = db.Column(db.Boolean, default=True)
    one_cikan       = db.Column(db.Boolean, default=False)
    badge_yeni      = db.Column(db.Boolean, default=False)
    badge_populer   = db.Column(db.Boolean, default=False)
    badge_acili     = db.Column(db.Boolean, default=False)
    aci_seviyesi    = db.Column(db.Integer, default=2)
    alerjen_notu    = db.Column(db.String(255), default='')
    alerjen_notu_en = db.Column(db.String(255), default='')
    kalori          = db.Column(db.Integer, default=0)
    servis_suresi_dk= db.Column(db.Integer, default=0)
    calorie         = db.Column(db.Integer, nullable=True)
    portion_weight  = db.Column(db.String(80), nullable=True)
    meat_origin     = db.Column(db.String(255), nullable=True)
    allergens       = db.Column(db.JSON, nullable=True, default=list)
    contains_alcohol = db.Column(db.Boolean, default=False)
    goruntuleme     = db.Column(db.Integer, default=0)
    sira            = db.Column(db.Integer, default=0)
    urun_tipi       = db.Column(db.String(10), default='standart')  # standart / builder


class QRCodeItem(db.Model):
    id          = db.Column(db.Integer, primary_key=True)
    tenant_id   = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False)
    isim        = db.Column(db.String(100), nullable=False)
    hedef_url   = db.Column(db.String(255), nullable=False)
    dosya       = db.Column(db.String(255), nullable=False)
    kilitli     = db.Column(db.Boolean, default=True)
    silme_hazir = db.Column(db.Boolean, default=False)
    renk_on     = db.Column(db.String(20), default='#000000')
    renk_arka   = db.Column(db.String(20), default='#ffffff')
    logo_var    = db.Column(db.Boolean, default=False)


class Musteri(db.Model):
    id            = db.Column(db.Integer, primary_key=True)
    # Kimlik
    musteri_kodu  = db.Column(db.String(20), unique=True, nullable=False)  # MUS-0001
    referans_kodu = db.Column(db.String(20), unique=True, nullable=True)
    ad_soyad      = db.Column(db.String(120), nullable=False)
    telefon       = db.Column(db.String(30),  default='')
    email         = db.Column(db.String(120), default='')
    tc_vkn        = db.Column(db.String(20),  default='')
    sehir         = db.Column(db.String(60),  default='')
    ilce          = db.Column(db.String(60),  default='')
    notlar        = db.Column(db.Text,        default='')
    created_at    = db.Column(db.DateTime,    default=db.func.now())
    # Restoranlar bu müşteriye backref ile bağlı
    restoranlar   = db.relationship('Tenant', backref='musteri', lazy=True)
    tahsilatlar   = db.relationship('Tahsilat', backref='musteri', lazy=True)


class Tahsilat(db.Model):
    """Müşteri tahsilat kayıtları"""
    id            = db.Column(db.Integer, primary_key=True)
    musteri_id    = db.Column(db.Integer, db.ForeignKey('musteri.id'), nullable=False)
    tenant_id     = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=True)  # İsteğe bağlı: hangi restoran için
    tutar         = db.Column(db.Float, nullable=False)
    odeme_tipi    = db.Column(db.String(20), default='nakit')  # nakit / havale / kredi_karti / iban
    aciklama      = db.Column(db.String(255), default='')
    odeme_tarihi  = db.Column(db.DateTime, default=db.func.now())
    created_at    = db.Column(db.DateTime, default=db.func.now())
    created_by    = db.Column(db.String(60), default='superadmin')  # Kim girdi


# ═══════════════════════════════════════════════════════════════
#  BUILDER SİPARİS MODÜLÜ MODELLERİ
# ═══════════════════════════════════════════════════════════════

class BuilderGrup(db.Model):
    """Builder ürünleri için seçenek grupları (Boy, Protein, Garnitür vb.)"""
    id            = db.Column(db.Integer, primary_key=True)
    tenant_id     = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False)
    urun_id       = db.Column(db.Integer, db.ForeignKey('urun.id'), nullable=True)  # null = tüm ürünler için
    isim          = db.Column(db.String(80), nullable=False)
    isim_en       = db.Column(db.String(80), default='')
    aciklama      = db.Column(db.String(255), default='')
    ikon          = db.Column(db.String(50), default='')
    sira          = db.Column(db.Integer, default=0)
    zorunlu       = db.Column(db.Boolean, default=False)
    min_secim     = db.Column(db.Integer, default=0)
    max_secim     = db.Column(db.Integer, default=1)
    secim_tipi    = db.Column(db.String(10), default='radio')  # radio / checkbox / dropdown
    Gorsel_goster = db.Column(db.Boolean, default=False)
    fiyat_goster  = db.Column(db.Boolean, default=True)
    durum         = db.Column(db.Boolean, default=True)
    secenekler    = db.relationship('BuilderSecenek', backref='grup', lazy=True, cascade='all, delete-orphan')


class BuilderSecenek(db.Model):
    """Builder grupları için seçenekler (Kajun Tavuk, Domates vb.)"""
    id            = db.Column(db.Integer, primary_key=True)
    grup_id       = db.Column(db.Integer, db.ForeignKey('builder_grup.id'), nullable=False)
    ad            = db.Column(db.String(80), nullable=False)
    ad_en         = db.Column(db.String(80), default='')
    fiyat_farki   = db.Column(db.Float, default=0)
    resim         = db.Column(db.String(255), default='')
    varsayilan    = db.Column(db.Boolean, default=False)
    sira          = db.Column(db.Integer, default=0)
    durum         = db.Column(db.Boolean, default=True)


class Siparis(db.Model):
    """Müşteri siparişleri"""
    id            = db.Column(db.Integer, primary_key=True)
    tenant_id     = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False)
    masa_no       = db.Column(db.String(20), default='')
    musteri_adi   = db.Column(db.String(120), default='')
    siparis_notu  = db.Column(db.Text, default='')
    toplam_fiyat  = db.Column(db.Float, default=0)
    durum         = db.Column(db.String(20), default='bekliyor')  # bekliyor / hazirlaniyor / hazir / teslim_edildi / iptal
    created_at    = db.Column(db.DateTime, default=db.func.now())
    updated_at    = db.Column(db.DateTime, default=db.func.now(), onupdate=db.func.now())
    detaylar      = db.relationship('SiparisDetay', backref='siparis', lazy=True, cascade='all, delete-orphan')


class SiparisDetay(db.Model):
    """Sipariş detayları (seçilen ürünler ve seçenekler)"""
    id            = db.Column(db.Integer, primary_key=True)
    siparis_id    = db.Column(db.Integer, db.ForeignKey('siparis.id'), nullable=False)
    urun_id       = db.Column(db.Integer, db.ForeignKey('urun.id'), nullable=False)
    urun_adi      = db.Column(db.String(120), nullable=False)
    urun_fiyati   = db.Column(db.Float, default=0)
    miktar        = db.Column(db.Integer, default=1)
    secenekler    = db.Column(db.JSON, default=list)  # [{"secenek_adi": "Kajun", "grup_adi": "Protein", "fiyat": 15}]
    detay_toplam  = db.Column(db.Float, default=0)


class Yazici(db.Model):
    """ESC/POS yazıcıları için yönetim"""
    id            = db.Column(db.Integer, primary_key=True)
    tenant_id     = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False)
    yazici_adi    = db.Column(db.String(80), nullable=False)
    ip_adresi     = db.Column(db.String(50), default='')
    port          = db.Column(db.Integer, default=9100)
    kagit_genisligi = db.Column(db.Integer, default=58)  # 58 / 80
    otomatik_yazdir = db.Column(db.Boolean, default=True)
    durum         = db.Column(db.Boolean, default=True)
    created_at    = db.Column(db.DateTime, default=db.func.now())


# ══════════════════════════════════════════════
#  YARDIMCILAR
# ══════════════════════════════════════════════
def upload_dir(slug, sub=''):
    # Vercel'de dosya sistemi salt okunur; sadece /tmp yazılabilir
    base = '/tmp/uploads' if IS_VERCEL else app.config['UPLOAD_FOLDER']
    path = os.path.join(base, slug, sub) if sub else os.path.join(base, slug)
    os.makedirs(path, exist_ok=True)
    return path


def allowed(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXT


def process_image(file, max_size=(1200, 1200), quality=85):
    """Görseli işler: resize ve optimize eder"""
    try:
        img = Image.open(file)
        img = img.convert('RGB')
        
        # Aspect ratio koruyarak resize
        img.thumbnail(max_size, Image.Resampling.LANCZOS)
        
        # Optimize et ve kaydet
        output = BytesIO()
        img.save(output, format='JPEG', quality=quality, optimize=True)
        output.seek(0)
        return output
    except Exception as e:
        print(f'Görsel işleme hatası: {e}')
        return None


def store_file(file, slug, sub, name, content_type='image/jpeg'):
    """Dosyayı aktif depoya yazar: Supabase -> R2 -> yerel(/tmp). URL veya dosya adı döner.
    Hata olursa Exception fırlatır (çağıran yakalar)."""
    key = f'{slug}/{sub}/{name}' if sub else f'{slug}/{name}'

    if SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY:
        return upload_to_supabase(file, key, content_type)

    if R2_ACCESS_KEY and R2_SECRET_KEY and R2_ENDPOINT:
        s3 = boto3.client('s3',
            aws_access_key_id=R2_ACCESS_KEY,
            aws_secret_access_key=R2_SECRET_KEY,
            endpoint_url=R2_ENDPOINT)
        if hasattr(file, 'seek'):
            file.seek(0)
        s3.upload_fileobj(file, R2_BUCKET, key, ExtraArgs={'ContentType': content_type})
        return f'{R2_PUBLIC_URL.rstrip("/")}/{key}'

    if IS_VERCEL:
        # Vercel'de /tmp kalıcı değil: sessizce kaybolan görsel yerine net hata ver
        raise RuntimeError('Görsel depolama ayarlı değil: Vercel env değişkenlerine '
                           'SUPABASE_URL ve SUPABASE_SERVICE_ROLE_KEY ekleyin.')

    target = os.path.join(upload_dir(slug, sub), name)
    if hasattr(file, 'save'):
        file.save(target)
    else:
        if hasattr(file, 'seek'):
            file.seek(0)
        with open(target, 'wb') as f:
            f.write(file.read())
    return name


def save_img(file, slug, sub, process=True):
    if not file or not file.filename:
        return None
    if not allowed(file.filename):
        flash('Desteklenmeyen dosya türü. PNG, JPG, JPEG, JFIF, WEBP veya GIF yükleyin.', 'error')
        return None
    ext = file.filename.rsplit('.', 1)[1].lower()
    name = f'{uuid.uuid4().hex}.{ext}'
    content_type = {'png': 'image/png', 'webp': 'image/webp', 'gif': 'image/gif'}.get(ext, 'image/jpeg')

    if process:
        processed = process_image(file)
        if processed is None:
            flash('Görsel okunamadı. Lütfen geçerli bir görsel yükleyin.', 'error')
            return None
        file = processed
        name = f'{uuid.uuid4().hex}.jpg'
        content_type = 'image/jpeg'

    try:
        value = store_file(file, slug, sub, name, content_type)
        print(f'Görsel kaydedildi: {value}')
        return value
    except Exception as e:
        print(f'Görsel yükleme hatası: {e}')
        flash(f'Görsel yüklenemedi: {e}', 'error')
        return None


def _image_in_use(value):
    """Aynı görsel başka bir kayıtta kullanılıyorsa silinmemeli."""
    for model, cols in ((Tenant, ('logo', 'banner')), (Kategori, ('resim', 'banner')),
                        (Urun, ('resim',)), (BuilderSecenek, ('resim',))):
        for c in cols:
            if model.query.filter(getattr(model, c) == value).first():
                return True
    return False


def delete_stored_image(value, slug=None, sub=None):
    """Depodaki dosyayı siler (en iyi çaba). DB'de hâlâ referans varsa dokunmaz."""
    value = (value or '').strip()
    if not value:
        return
    try:
        if _image_in_use(value):
            return
        sb_prefix = f'{SUPABASE_URL}/storage/v1/object/public/{SUPABASE_STORAGE_BUCKET}/'
        if SUPABASE_URL and value.startswith(sb_prefix):
            path = unquote(value[len(sb_prefix):])
            http_req.delete(
                f'{SUPABASE_URL}/storage/v1/object/{SUPABASE_STORAGE_BUCKET}/{quote(path, safe="/")}',
                headers={'Authorization': f'Bearer {SUPABASE_SERVICE_ROLE_KEY}',
                         'apikey': SUPABASE_SERVICE_ROLE_KEY}, timeout=15)
        elif R2_PUBLIC_URL and value.startswith(R2_PUBLIC_URL.rstrip('/') + '/'):
            key = value[len(R2_PUBLIC_URL.rstrip('/')) + 1:]
            boto3.client('s3', aws_access_key_id=R2_ACCESS_KEY,
                         aws_secret_access_key=R2_SECRET_KEY,
                         endpoint_url=R2_ENDPOINT).delete_object(Bucket=R2_BUCKET, Key=key)
        elif not value.startswith(('http://', 'https://')) and slug and sub:
            p = os.path.join(upload_dir(slug, sub), os.path.basename(value))
            if os.path.isfile(p):
                os.remove(p)
    except Exception as e:
        print(f'Görsel silme (depo) uyarısı: {e}')


def img_url(value, slug='', sub=''):
    """Şablonlarda: {{ img_url(urun.resim, tenant.slug, 'urunler') }} -> tam URL veya static yolu."""
    v = (value or '').strip()
    if not v:
        return ''
    if v.startswith(('http://', 'https://', '//', '/')):
        return v
    return url_for('static', filename=f'uploads/{slug}/{sub}/{v}') if slug and sub else v

app.jinja_env.globals['img_url'] = img_url


def public_base():
    """QR/menü bağlantıları için kalıcı alan adı (PUBLIC_BASE_URL) veya isteğin alan adı."""
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL
    return request.host_url.rstrip('/')


def default_menu_url(slug):
    return f'{public_base()}/r/{slug}/'


def musteri_kodu_uret():
    son = Musteri.query.order_by(Musteri.id.desc()).first()
    num = (son.id + 1) if son else 1
    return f'MUS-{num:04d}'

def restoran_kodu_uret():
    son = Tenant.query.order_by(Tenant.id.desc()).first()
    num = (son.id + 1) if son else 1
    return f'QRM-{num:04d}'

def referans_kodu_uret(mid):
    return f'REF-{mid:04d}'

def clean(v, d=''):  return (v or d).strip()
def parse_price(v):
    """Fiyatı güvenle sayıya çevirir. 400 / 400,5 / 400.50 / 1.250,50 / 1,250.50 / '400 TL' / '₺400' kabul edilir.
    Geçersizse None döner (çağıran taraf kullanıcıya hata göstermelidir)."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        n = float(v)
    else:
        s = re.sub(r'(?i)₺|tl|try', '', str(v)).strip()
        if re.search(r'[A-Za-z]', s):          # 1e5, abc, 12x gibi girişleri reddet
            return None
        s = re.sub(r'[^\d,.\-]', '', s)
        if not s or s in ('-', '.', ','):
            return None
        if ',' in s and '.' in s:
            if s.rfind(',') > s.rfind('.'):      # 1.250,50
                s = s.replace('.', '').replace(',', '.')
            else:                                 # 1,250.50
                s = s.replace(',', '')
        elif ',' in s:
            s = s.replace(',', '.')               # 400,5
        elif s.count('.') > 1:
            s = s.replace('.', '')                # 1.250.000
        elif '.' in s:
            ondalik = s.split('.')[1]
            tam = s.split('.')[0].lstrip('-')
            if len(ondalik) == 3 and tam not in ('', '0'):   # 1.250 -> binlik ayracı
                s = s.replace('.', '')
        try:
            n = float(s)
        except ValueError:
            return None
    if n != n or n in (float('inf'), float('-inf')):
        return None
    return round(n, 2)


def _fit(model, field, value):
    """Metni kolonun izin verdiği uzunluğa kırpar (uzun girişte veritabanı hatası olmasın)."""
    v = '' if value is None else str(value)
    ln = getattr(model.__table__.columns[field].type, 'length', None)
    return v[:ln] if ln else v


def parse_int(v, default=0, lo=None, hi=None):
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return default
    if lo is not None: n = max(lo, n)
    if hi is not None: n = min(hi, n)
    return n


def format_try(v):
    """1250.5 -> '1.250,50' (Türkiye formatı)"""
    try:
        s = f'{float(v or 0):,.2f}'
    except (TypeError, ValueError):
        s = '0.00'
    return s.replace(',', '§').replace('.', ',').replace('§', '.')


RESERVED_SLUGS = {'admin', 'superadmin', 'static', 'api', 'r', 'login', 'logout'}

def slugify_tr(s):
    s = (s or '').strip().lower()
    s = s.replace('\u0307', '').translate(str.maketrans('çğıöşüâî', 'cgiosuai'))
    s = re.sub(r'[^a-z0-9]+', '-', s).strip('-')
    return s[:60]


def _as_bool(v, default=False):
    if v is None: return default
    if isinstance(v, bool): return v
    if isinstance(v, (int, float)): return bool(v)
    s = str(v).strip().lower()
    if s in ('1', 'true', 'yes', 'on', 'evet'): return True
    if s in ('0', 'false', 'no', 'off', '', 'hayir', 'hayır'): return False
    return default

def get_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80)); ip = s.getsockname()[0]; s.close(); return ip
    except: return '127.0.0.1'

def ok(m):  flash(m, 'success')
def err(m): flash(m, 'error')


def normalize_time(v, fallback):
    raw = clean(v, fallback)
    parts = raw.split(':')
    if len(parts) != 2:
        return fallback
    try:
        hh = max(0, min(23, int(parts[0])))
        mm = max(0, min(59, int(parts[1])))
    except ValueError:
        return fallback
    return f'{hh:02d}:{mm:02d}'


def stamp_price_update(tenant):
    tenant.son_fiyat_guncelleme = datetime.now()


def parse_calorie(value):
    """'250', '250 kcal', '250,0' gibi girişleri tamsayıya çevirir. Boş/geçersiz -> None."""
    raw = clean(value)
    if not raw:
        return None
    m = re.search(r'\d+(?:[.,]\d+)?', raw)
    if not m:
        return None
    try:
        n = int(round(float(m.group(0).replace(',', '.'))))
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def normalize_allergens(value):
    if not value:
        return []
    if isinstance(value, list):
        return [clean(a) for a in value if clean(a)]
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return []
        if raw.startswith('['):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [clean(a) for a in parsed if clean(a)]
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
        return [a.strip() for a in raw.split(',') if a.strip()]
    return []


def parse_allergens_from_form():
    seen, items = set(), []
    for key in ('allergens', 'alerjenler'):
        for raw in request.form.getlist(key):
            val = clean(raw)
            if val and val not in seen:
                seen.add(val)
                items.append(val)
    return items


# Formdaki alan adı takma adları (panel formu hangi adı kullanırsa kullansın kayıt çalışsın)
_CAL_KEYS   = ('calorie', 'kalori', 'kcal')
_PORT_KEYS  = ('portion_weight', 'gramaj', 'porsiyon')
_MEAT_KEYS  = ('meat_origin', 'et_kokeni', 'et_karisimi')
_ALC_KEYS   = ('contains_alcohol', 'alkol', 'alkol_icerir')
_ALG_KEYS   = ('allergens', 'alerjenler')


def _first_key(form, keys):
    return next((k for k in keys if k in form), None)


def apply_legal_product_fields(urun):
    """Kalori, gramaj, et kökeni, alkol, alerjenler.
    Formda ilgili alanlar HİÇ yoksa (ör. sadece ad/fiyat düzenleyen mini form) mevcut değerleri SİLMEZ."""
    f = request.form
    cal_k, port_k, meat_k = _first_key(f, _CAL_KEYS), _first_key(f, _PORT_KEYS), _first_key(f, _MEAT_KEYS)
    alc_k, alg_k = _first_key(f, _ALC_KEYS), _first_key(f, _ALG_KEYS)
    section_sent = any((cal_k, port_k, meat_k, alc_k, alg_k)) or f.get('legal_fields') == '1'
    if not section_sent:
        return

    if cal_k:
        c = parse_calorie(f.get(cal_k))
        urun.calorie = c
        urun.kalori = c or 0          # eski kolonla senkron
    if port_k:
        urun.portion_weight = (clean(f.get(port_k)) or None)
        if urun.portion_weight: urun.portion_weight = urun.portion_weight[:80]
    if meat_k:
        urun.meat_origin = (clean(f.get(meat_k)) or None)
        if urun.meat_origin: urun.meat_origin = urun.meat_origin[:255]
    # Onay kutuları: bölüm gönderildiyse işaretsiz = False
    urun.contains_alcohol = any(_as_bool(f.get(k)) for k in _ALC_KEYS if k in f)
    allergens = parse_allergens_from_form()
    urun.allergens = allergens
    urun.alerjen_notu = ', '.join(allergens)[:255]
    urun.alerjen_notu_en = urun.alerjen_notu


def product_to_dict(urun):
    """Menü şablonu ve API için ürünün TÜM alanları (eksik dil alanı -> EN -> TR yedeği)."""
    kal = urun.calorie if urun.calorie else (urun.kalori or None)
    def tr_en(tr, en): return en or tr
    return {
        'id': urun.id,
        'kategori_id': urun.kategori_id,
        'isim': urun.isim,
        'isim_en': urun.isim_en or urun.isim,
        'isim_ru': urun.isim_ru or urun.isim_en or urun.isim,
        'isim_it': urun.isim_it or urun.isim_en or urun.isim,
        'isim_de': urun.isim_de or urun.isim_en or urun.isim,
        'isim_fr': urun.isim_fr or urun.isim_en or urun.isim,
        'fiyat': float(urun.fiyat or 0),
        'aciklama': urun.aciklama or '',
        'aciklama_en': urun.aciklama_en or urun.aciklama or '',
        'aciklama_ru': urun.aciklama_ru or urun.aciklama_en or urun.aciklama,
        'aciklama_it': urun.aciklama_it or urun.aciklama_en or urun.aciklama,
        'aciklama_de': urun.aciklama_de or urun.aciklama_en or urun.aciklama,
        'aciklama_fr': urun.aciklama_fr or urun.aciklama_en or urun.aciklama,
        'resim': urun.resim or '',   # None olursa şablon çökmesin
        'one_cikan': bool(urun.one_cikan),
        'badge_yeni': bool(urun.badge_yeni),
        'badge_populer': bool(urun.badge_populer),
        'badge_acili': bool(urun.badge_acili),
        'aci_seviyesi': urun.aci_seviyesi,
        'alerjen_notu': urun.alerjen_notu,
        'alerjen_notu_en': urun.alerjen_notu_en or urun.alerjen_notu,
        'calorie': kal,
        'kalori': kal,
        'portion_weight': urun.portion_weight,
        'meat_origin': urun.meat_origin,
        'allergens': normalize_allergens(urun.allergens or urun.alerjen_notu),
        'contains_alcohol': bool(urun.contains_alcohol),
        'servis_suresi_dk': urun.servis_suresi_dk,
        'goruntuleme': urun.goruntuleme,
        'sira': urun.sira,
        'urun_tipi': urun.urun_tipi or 'standart',
    }


def ensure_schema():
    column_sql = {
        'super_admin': {
            'email': "email VARCHAR(120) DEFAULT ''",
            'security_question': "security_question VARCHAR(255) DEFAULT ''",
            'security_answer': "security_answer VARCHAR(255) DEFAULT ''",
        },
        'tenant': {
            'referrer_id': 'referrer_id INTEGER',
            'acilis_saati': "acilis_saati VARCHAR(5) DEFAULT '10:00'",
            'kapanis_saati': "kapanis_saati VARCHAR(5) DEFAULT '23:30'",
            'son_fiyat_guncelleme': 'son_fiyat_guncelleme DATETIME',
            'service_fee_percentage': 'service_fee_percentage FLOAT DEFAULT 0',
            'menu_gorunum': "menu_gorunum VARCHAR(10) DEFAULT 'liste'",
            'menu_modu': "menu_modu VARCHAR(10) DEFAULT 'klasik'",
            'white_mod': 'white_mod BOOLEAN DEFAULT FALSE',
            'wifi_sifresi': "wifi_sifresi VARCHAR(100) DEFAULT ''",
        },
        'musteri': {
            'referans_kodu': 'referans_kodu VARCHAR(20)',
        },
        'urun': {
            'aci_seviyesi': 'aci_seviyesi INTEGER DEFAULT 2',
            'goruntuleme': 'goruntuleme INTEGER DEFAULT 0',
            'alerjen_notu': "alerjen_notu VARCHAR(255) DEFAULT ''",
            'alerjen_notu_en': "alerjen_notu_en VARCHAR(255) DEFAULT ''",
            'kalori': 'kalori INTEGER DEFAULT 0',
            'servis_suresi_dk': 'servis_suresi_dk INTEGER DEFAULT 0',
            'calorie': 'calorie INTEGER',
            'portion_weight': 'portion_weight VARCHAR(80)',
            'meat_origin': 'meat_origin VARCHAR(255)',
            'allergens': "allergens TEXT DEFAULT '[]'",
            'contains_alcohol': 'contains_alcohol BOOLEAN DEFAULT FALSE',
            'urun_tipi': "urun_tipi VARCHAR(10) DEFAULT 'standart'",
        },
        'kategori': {
            'aciklama': "aciklama VARCHAR(255) DEFAULT ''",
            'aciklama_en': "aciklama_en VARCHAR(255) DEFAULT ''",
            'ikon': "ikon VARCHAR(50) DEFAULT ''",
        },
    }

    is_sqlite = 'sqlite' in str(db.engine.url)

    with db.engine.connect() as conn:
        for table_name, columns in column_sql.items():
            if is_sqlite:
                rows = conn.execute(text(f"PRAGMA table_info('{table_name}')")).fetchall()
                mevcut = {row[1] for row in rows}
                for col_name, ddl in columns.items():
                    if col_name not in mevcut:
                        conn.execute(text(f'ALTER TABLE {table_name} ADD COLUMN {ddl}'))
            else:
                # PostgreSQL: bilgi şemasından kolon listesini al (prepared statement yok)
                rows = conn.execute(text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = :t AND table_schema = 'public'"
                ), {'t': table_name}).fetchall()
                mevcut = {row[0] for row in rows}
                for col_name, ddl in columns.items():
                    if col_name not in mevcut:
                        try:
                            conn.execute(text(f'ALTER TABLE {table_name} ADD COLUMN ' + ddl.replace(' DATETIME', ' TIMESTAMP')))
                            conn.commit()
                        except Exception:
                            conn.rollback()

        # Güvenli UPDATE'ler
        try:
            conn.execute(text("UPDATE tenant SET acilis_saati = '10:00' WHERE acilis_saati IS NULL OR acilis_saati = ''"))
            conn.execute(text("UPDATE tenant SET kapanis_saati = '23:30' WHERE kapanis_saati IS NULL OR kapanis_saati = ''"))
            conn.execute(text("UPDATE tenant SET service_fee_percentage = 0 WHERE service_fee_percentage IS NULL"))
            conn.execute(text("UPDATE urun SET contains_alcohol = FALSE WHERE contains_alcohol IS NULL"))
            conn.execute(text("UPDATE urun SET calorie = kalori WHERE calorie IS NULL AND kalori > 0"))
            conn.commit()
        except Exception:
            conn.rollback()

    # Yeni tabloları oluştur (sadece local SQLite için)
    # Vercel/PostgreSQL production'da database zaten var
    if 'sqlite' in str(db.engine.url):
        db.create_all()

    # allergens alanı normalize
    try:
        for urun in Urun.query.all():
            changed = False
            if urun.allergens is None:
                urun.allergens = []
                changed = True
            if not urun.allergens and urun.alerjen_notu:
                parsed = [a.strip() for a in urun.alerjen_notu.split(',') if a.strip()]
                if parsed:
                    urun.allergens = parsed
                    changed = True
            if changed:
                db.session.add(urun)
        db.session.commit()
    except Exception:
        db.session.rollback()


# ══════════════════════════════════════════════
#  VERİTABANI BAŞLATMA (Sadece local SQLite için)
# ══════════════════════════════════════════════
# Vercel/PostgreSQL production'da database zaten var, initialization gerekmiyor
# DATABASE_URL kontrolü ile SQLite tespiti (application context gerektirmez)
_db_url = os.environ.get('DATABASE_URL', 'sqlite:///saas.db')
if 'sqlite' in _db_url:
    with app.app_context():
        db.create_all()
        ensure_schema()
        if not SuperAdmin.query.first():
            sa = SuperAdmin(username='superadmin')
            sa.set_password('superadmin123')
            db.session.add(sa)
            db.session.commit()
        changed = False
        for musteri in Musteri.query.order_by(Musteri.id).all():
            if not musteri.referans_kodu:
                musteri.referans_kodu = referans_kodu_uret(musteri.id)
                changed = True
        if changed:
            db.session.commit()


# ── Dekoratörler ─────────────────────────────
@app.cli.command('init-db')
def init_db_command():
    """Yeni ortamda tabloları kurar/eksik kolonları ekler:  flask --app app init-db"""
    db.create_all()
    ensure_schema()
    pw = os.environ.get('SUPERADMIN_PASSWORD', '')
    if not SuperAdmin.query.first():
        if len(pw) >= 8:
            sa = SuperAdmin(username='superadmin'); sa.set_password(pw)
            db.session.add(sa); db.session.commit()
            print('Süper admin oluşturuldu (kullanıcı adı: superadmin).')
        else:
            print('Süper admin oluşturulmadı: SUPERADMIN_PASSWORD (en az 8 karakter) tanımlayın.')
    print('Veritabanı şeması hazır.')


def sa_required(f):
    @wraps(f)
    def w(*a, **kw):
        if not session.get('sa_id'):
            return redirect(url_for('sa_login'))
        return f(*a, **kw)
    return w


def login_required(f):
    @wraps(f)
    def w(*a, **kw):
        slug   = kw.get('slug')
        tenant = Tenant.query.filter_by(slug=slug, aktif=True).first_or_404()
        uid    = session.get(f't_{slug}')
        if not uid:
            return redirect(url_for('t_login', slug=slug))
        user = Kullanici.query.filter_by(id=uid, tenant_id=tenant.id).first()
        if not user:
            session.pop(f't_{slug}', None)
            return redirect(url_for('t_login', slug=slug))
        return f(*a, **kw, tenant=tenant, me=user)
    return w


@app.context_processor
def ctx():
    sid = session.get('sa_id')
    return {'sa': SuperAdmin.query.get(sid) if sid else None}


# ══════════════════════════════════════════════
#  QR ÜRETİCİ
# ══════════════════════════════════════════════
def make_qr(url, fg='#000000', bg='#ffffff', logo=None):
    def h(c):
        c = c.lstrip('#')
        return tuple(int(c[i:i+2], 16) for i in (0, 2, 4))

    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=14, border=3)
    qr.add_data(url); qr.make(fit=True)
    img = qr.make_image(fill_color=h(fg), back_color=h(bg)).convert('RGBA')

    logo_img = None
    if logo is not None:
        try:
            if isinstance(logo, str):
                logo_img = Image.open(logo) if os.path.exists(logo) else None
            else:
                logo_img = Image.open(logo)
        except Exception as e:
            print(f'QR logosu açılamadı: {e}')
            logo_img = None
    if logo_img is not None:
        qw, qh = img.size
        area   = int(min(qw, qh) * 0.22)
        pad    = int(area * 0.18)
        csz    = area + pad * 2

        sh = Image.new('RGBA', (csz+8, csz+8), (0,0,0,0))
        ImageDraw.Draw(sh).ellipse((4,4,csz+4,csz+4), fill=(0,0,0,60))
        sh = sh.filter(ImageFilter.GaussianBlur(4))

        ci = Image.new('RGBA', (csz, csz), (0,0,0,0))
        ImageDraw.Draw(ci).ellipse((0,0,csz-1,csz-1), fill=(255,255,255,255))

        lo = logo_img.convert('RGBA').resize((area, area), Image.LANCZOS)
        mk = Image.new('L', (area, area), 0)
        ImageDraw.Draw(mk).ellipse((0,0,area,area), fill=255)
        lr = Image.new('RGBA', (area, area), (0,0,0,0))
        lr.paste(lo, (0,0), mk); ci.paste(lr, (pad,pad), lr)

        px, py = (qw-csz)//2, (qh-csz)//2
        img.paste(sh, (px-4, py-4), sh)
        img.paste(ci, (px, py), ci)
    return img


# ══════════════════════════════════════════════
#  SÜPER ADMİN
# ══════════════════════════════════════════════
@app.route('/')
def root(): return redirect(url_for('sa_login'))


@app.route('/superadmin/login', methods=['GET','POST'])
def sa_login():
    if request.method == 'POST':
        sa = SuperAdmin.query.filter_by(username=clean(request.form.get('username'))).first()
        if sa and sa.check_password(request.form.get('password','')):
            session['sa_id'] = sa.id
            return redirect(url_for('sa_panel'))
        err('Hatalı giriş.')
    return render_template('superadmin/login.html')


@app.route('/superadmin/sifremi-unuttum', methods=['GET','POST'])
def sa_forgot_password():
    if request.method == 'POST':
        username = clean(request.form.get('username', ''))
        sa = SuperAdmin.query.filter_by(username=username).first()

        if not sa:
            err('Bu kullanıcı adına sahip bir hesap bulunamadı.')
        elif not sa.security_question or not sa.security_answer:
            err('Bu hesap için güvenlik sorusu tanımlanmamış. Lütfen sistem yöneticisi ile iletişime geçin.')
        else:
            session['forgot_username'] = username
            return redirect(url_for('sa_reset_password'))

    return render_template('superadmin/forgot_password.html')


@app.route('/superadmin/sifre-sifirla', methods=['GET','POST'])
def sa_reset_password():
    username = session.get('forgot_username')
    if not username:
        return redirect(url_for('sa_forgot_password'))

    sa = SuperAdmin.query.filter_by(username=username).first()
    if not sa:
        session.pop('forgot_username', None)
        err('Kullanıcı bulunamadı.')
        return redirect(url_for('sa_forgot_password'))

    if request.method == 'POST':
        answer = clean(request.form.get('security_answer', ''))
        new_password = request.form.get('new_password', '')
        new_password2 = request.form.get('new_password2', '')

        if answer.lower() != sa.security_answer.lower():
            err('Güvenlik sorusunun cevabı yanlış.')
        elif len(new_password) < 8:
            err('Yeni şifre en az 8 karakter olmalı.')
        elif new_password != new_password2:
            err('Şifreler eşleşmiyor.')
        else:
            sa.set_password(new_password)
            db.session.commit()
            session.pop('forgot_username', None)
            ok('Şifreniz başarıyla sıfırlandı. Yeni şifrenizle giriş yapabilirsiniz.')
            return redirect(url_for('sa_login'))

    return render_template('superadmin/reset_password.html', security_question=sa.security_question)


@app.route('/superadmin/logout')
def sa_logout():
    session.pop('sa_id', None)
    return redirect(url_for('sa_login'))


@app.route('/superadmin/sifre-degistir', methods=['POST'])
@sa_required
def sa_sifre_degistir():
    sa = SuperAdmin.query.get(session['sa_id'])
    eski  = request.form.get('eski_sifre', '')
    yeni  = request.form.get('yeni_sifre', '')
    yeni2 = request.form.get('yeni_sifre2', '')
    if not sa.check_password(eski):
        flash('Mevcut şifre yanlış.', 'error')
    elif len(yeni) < 8:
        flash('Yeni şifre en az 8 karakter olmalı.', 'error')
    elif yeni != yeni2:
        flash('Şifreler eşleşmiyor.', 'error')
    else:
        sa.set_password(yeni)
        db.session.commit()
        flash('Şifre başarıyla değiştirildi.', 'success')
    return redirect(url_for('sa_panel') + '#tab-ayarlar')


@app.route('/superadmin/guvenlik-ayarlari', methods=['POST'])
@sa_required
def sa_guvenlik_ayarlari():
    sa = SuperAdmin.query.get(session['sa_id'])
    sa.email = clean(request.form.get('email', ''))
    sa.security_question = clean(request.form.get('security_question', ''))
    sa.security_answer = clean(request.form.get('security_answer', ''))

    if not sa.security_question or not sa.security_answer:
        flash('Güvenlik sorusu ve cevabı boş bırakılamaz.', 'error')
    else:
        db.session.commit()
        flash('Güvenlik ayarları kaydedildi.', 'success')
    return redirect(url_for('sa_panel') + '#tab-ayarlar')


@app.route('/superadmin')
@sa_required
def sa_panel():
    now = datetime.now()
    tenants  = Tenant.query.order_by(Tenant.id.desc()).all()
    musteriler = Musteri.query.order_by(Musteri.id.desc()).all()

    for t in tenants:
        if t.lisans_bitis and t.lisans_bitis < now and t.aktif:
            t.aktif = False
    db.session.commit()

    yaklasan      = [t for t in tenants if t.lisans_bitis and now < t.lisans_bitis < now + timedelta(days=30)]
    suresi_dolmus = [t for t in tenants if t.lisans_bitis and t.lisans_bitis < now]

    # Kasa takibi istatistikleri
    tahsil_edilen = sum(t.ucret or 0 for t in tenants if t.odendi_mi)
    bekleyen_tutar = sum(t.ucret or 0 for t in tenants if not t.odendi_mi)
    odeme_nakit = sum(t.ucret or 0 for t in tenants if t.odeme_tipi == 'nakit' and t.odendi_mi)
    odeme_havale = sum(t.ucret or 0 for t in tenants if t.odeme_tipi == 'havale' and t.odendi_mi)
    odeme_kredi = sum(t.ucret or 0 for t in tenants if t.odeme_tipi == 'kredi' and t.odendi_mi)

    stats = dict(
        toplam_musteri=len(musteriler),
        toplam=len(tenants),
        aktif=sum(1 for t in tenants if t.aktif),
        pro=sum(1 for t in tenants if t.paket=='pro'),
        kurumsal=sum(1 for t in tenants if t.paket=='kurumsal'),
        deneme=sum(1 for t in tenants if t.paket=='deneme'),
        toplam_gorunum=sum(t.view_count or 0 for t in tenants),
        toplam_gelir=sum(t.ucret or 0 for t in tenants),
        tahsil_edilen=tahsil_edilen,
        bekleyen_tutar=bekleyen_tutar,
        odeme_nakit=odeme_nakit,
        odeme_havale=odeme_havale,
        odeme_kredi=odeme_kredi,
        yaklasan_lisans=len(yaklasan),
        suresi_dolmus=len(suresi_dolmus),
        odeme_bekleyen=sum(1 for t in tenants if not t.odendi_mi),
    )

    def shift_month(base, delta):
        month_index = base.month - 1 + delta
        year = base.year + month_index // 12
        month = month_index % 12 + 1
        return datetime(year, month, 1)

    ay_adlari = ['Oca', 'Sub', 'Mar', 'Nis', 'May', 'Haz', 'Tem', 'Agu', 'Eyl', 'Eki', 'Kas', 'Ara']
    month_slots = [shift_month(datetime(now.year, now.month, 1), offset) for offset in range(-5, 1)]
    gelir_haritasi = {slot.strftime('%Y-%m'): 0 for slot in month_slots}
    for tenant in tenants:
        gelir_tarihi = tenant.sozlesme_tarihi or tenant.created_at
        if not gelir_tarihi:
            continue
        key = gelir_tarihi.strftime('%Y-%m')
        if key in gelir_haritasi:
            gelir_haritasi[key] += tenant.ucret or 0
    chart_labels = [ay_adlari[slot.month - 1] for slot in month_slots]
    chart_values = [round(gelir_haritasi[slot.strftime('%Y-%m')], 2) for slot in month_slots]
    chart_max = max(chart_values) if any(chart_values) else 1

    odeme_bekleyenler = sorted(
        [t for t in tenants if not t.odendi_mi],
        key=lambda t: (t.lisans_bitis or datetime.max, t.restoran_adi.lower())
    )[:8]

    top_referrers = []
    for musteri in musteriler:
        referred = [t for t in tenants if t.referrer_id == musteri.id]
        if referred:
            top_referrers.append({
                'musteri': musteri,
                'count': len(referred),
                'gelir': sum(t.ucret or 0 for t in referred),
            })
    top_referrers.sort(key=lambda item: (-item['count'], -item['gelir'], item['musteri'].ad_soyad.lower()))

    return render_template('superadmin/dashboard.html',
        tenants=tenants, musteriler=musteriler, stats=stats,
        yaklasan=yaklasan, suresi_dolmus=suresi_dolmus, now=now,
        chart_labels=chart_labels, chart_values=chart_values, chart_max=chart_max,
        odeme_bekleyenler=odeme_bekleyenler, top_referrers=top_referrers[:8])


@app.route('/superadmin/ekle', methods=['POST'])
@sa_required
def sa_ekle():
    slug  = slugify_tr(request.form.get('slug', ''))
    isim  = clean(request.form.get('restoran_adi', 'Yeni Restoran'), 'Yeni Restoran')[:120]
    pw    = request.form.get('password', '') or ''
    paket = clean(request.form.get('paket', 'temel'), 'temel')[:20]

    if len(slug) < 2 or slug in RESERVED_SLUGS:
        err('Geçerli bir slug girin (en az 2 karakter; harf, rakam ve tire).'); return redirect(url_for('sa_panel'))
    if len(pw) < 6:
        err('Yönetici şifresi en az 6 karakter olmalı.'); return redirect(url_for('sa_panel'))
    if Tenant.query.filter_by(slug=slug).first():
        err(f'"{slug}" zaten kullanımda.'); return redirect(url_for('sa_panel'))

    try:
        t = Tenant(slug=slug, restoran_adi=isim, paket=paket)
        db.session.add(t); db.session.flush()
        u = Kullanici(tenant_id=t.id, username='admin', is_superuser=True)
        u.set_password(pw); db.session.add(u)
        db.session.commit()          # restoran + yönetici tek işlemde
    except Exception as e:
        db.session.rollback()
        print(f'Restoran oluşturma hatası: {e}')
        err(f'Restoran oluşturulamadı: {e}'); return redirect(url_for('sa_panel'))

    ok(f'"{isim}" oluşturuldu. Menü adresi: /r/{slug}/  |  Yönetici kullanıcı adı: admin')
    return redirect(url_for('sa_panel'))


@app.route('/superadmin/durum/<int:tid>')
@sa_required
def sa_durum(tid):
    t = Tenant.query.get_or_404(tid)
    t.aktif = not t.aktif; db.session.commit()
    ok('Durum güncellendi.'); return redirect(url_for('sa_panel'))


@app.route('/superadmin/sil/<int:tid>', methods=['POST'])
@sa_required
def sa_sil(tid):
    t = Tenant.query.get_or_404(tid)
    ad = t.restoran_adi
    try:
        db.session.delete(t); db.session.commit()
        ok(f'"{ad}" silindi. (Depodaki görseller güvenlik için silinmedi.)')
    except Exception as e:
        db.session.rollback()
        print(f'Restoran silme hatası: {e}')
        err('Restoran silinemedi: bağlı sipariş/yazıcı/builder kaydı olabilir. Önce yedek alın, '
            'silmek yerine "pasif" yapmayı düşünün.')
    return redirect(url_for('sa_panel'))


@app.route('/superadmin/paket/<int:tid>', methods=['POST'])
@sa_required
def sa_paket(tid):
    t = Tenant.query.get_or_404(tid)
    t.paket = request.form.get('paket','temel'); db.session.commit()
    ok('Paket güncellendi.'); return redirect(url_for('sa_panel'))


@app.route('/superadmin/musteri_ata/<int:tid>', methods=['POST'])
@sa_required
def sa_musteri_ata(tid):
    t = Tenant.query.get_or_404(tid)
    mid = request.form.get('musteri_id', '').strip()
    if mid:
        m = Musteri.query.get(int(mid))
        if m:
            t.musteri_id = m.id
            ok(f'"{t.restoran_adi}" → {m.ad_soyad} olarak atandı.')
        else:
            err('Müşteri bulunamadı.')
    else:
        t.musteri_id = None
        ok(f'"{t.restoran_adi}" müşterisi kaldırıldı.')
    db.session.commit()
    return redirect(url_for('sa_panel') + '#restoranlar')


# ══════════════════════════════════════════════
#  MÜŞTERİ MENÜSÜ (herkese açık)
# ══════════════════════════════════════════════
@app.route('/r/<slug>/')
def menu(slug):
    tenant = Tenant.query.filter_by(slug=slug, aktif=True).first_or_404()
    try:
        tenant.view_count = (tenant.view_count or 0) + 1
        db.session.commit()
    except Exception:
        db.session.rollback()

    session_key = f'lang_{slug}'
    cookie_key = f'menu_lang_{slug}'
    selected_lang = request.args.get('lang') or session.get(session_key) or request.cookies.get(cookie_key) or 'tr'
    if selected_lang not in SUPPORTED_LANGS:
        selected_lang = 'tr'
    session[session_key] = selected_lang
    
    # Dinamik menü verisi yapısını kullan
    menu_data = get_menu_data(slug)
    
    for product in menu_data['products']:
        product['has_builder_options'] = bool(product_builder_groups(
            product['id'], product['urun_tipi'], menu_data['builder_groups'],
        ))

    # Öne çıkan ürünleri filtrele
    one_cikanlar = [p for p in menu_data['products'] if p['one_cikan']]
    
    return render_template('menu/index.html', 
                         tenant=tenant, 
                         menu_data=menu_data,
                         one_cikan_urunler=one_cikanlar,
                         selected_lang=selected_lang)


@app.route('/r/<slug>/set-language', methods=['POST'])
def set_language(slug):
    tenant = Tenant.query.filter_by(slug=slug, aktif=True).first_or_404()
    payload = request.get_json(silent=True) or {}
    lang = (payload.get('lang') or request.form.get('lang') or '').strip().lower()
    if lang not in SUPPORTED_LANGS:
        return jsonify({'ok': False, 'error': 'unsupported_language'}), 400

    session_key = f'lang_{slug}'
    cookie_key = f'menu_lang_{slug}'
    session[session_key] = lang
    resp = jsonify({'ok': True, 'lang': lang, 'tenant': tenant.slug})
    resp.set_cookie(cookie_key, lang, max_age=60 * 60 * 24 * 180, samesite='Lax')
    return resp


@app.route('/r/<slug>/builder/<int:urun_id>')
def builder_product(slug, urun_id):
    tenant = Tenant.query.filter_by(slug=slug, aktif=True).first_or_404()
    urun = Urun.query.filter_by(id=urun_id, tenant_id=tenant.id, durum=True).first_or_404()
    
    session_key = f'lang_{slug}'
    selected_lang = session.get(session_key) or request.cookies.get(f'menu_lang_{slug}') or 'tr'
    if selected_lang not in SUPPORTED_LANGS:
        selected_lang = 'tr'
    
    menu_data = get_menu_data(slug)
    
    builder_gruplar = product_builder_groups(urun.id, urun.urun_tipi, menu_data['builder_groups'])
    if not builder_gruplar:
        return redirect(url_for('menu', slug=slug, _anchor=f'product-{urun.id}'))

    product_photo_url = urun.resim or ''
    if product_photo_url and not product_photo_url.startswith(('http://', 'https://', '/')):
        product_photo_url = url_for('static', filename=f'uploads/{slug}/urunler/{product_photo_url}')

    return render_template('menu/builder.html',
                           tenant=tenant,
                           urun=urun,
                           product_photo_url=product_photo_url,
                           builder_gruplar=builder_gruplar,
                           selected_lang=selected_lang)


@app.route('/r/<slug>/api/siparis_ekle', methods=['POST'])
def api_siparis_ekle(slug):
    tenant = Tenant.query.filter_by(slug=slug, aktif=True).first_or_404()
    payload = request.get_json(silent=True) or {}
    
    urun_id = payload.get('urun_id')
    miktar = payload.get('miktar', 1)
    secenekler = payload.get('secenekler', {})
    
    if not urun_id:
        return jsonify({'ok': False, 'error': 'Ürün ID gerekli'}), 400
    
    urun = Urun.query.filter_by(id=urun_id, tenant_id=tenant.id, durum=True).first()
    if not urun:
        return jsonify({'ok': False, 'error': 'Ürün bulunamadı'}), 404
    
    # Seçenekleri işle
    secenek_detaylari = []
    toplam_fiyat = urun.fiyat
    
    for grup_id, secenek_data in secenekler.items():
        grup = BuilderGrup.query.filter_by(id=int(grup_id), tenant_id=tenant.id).first()
        if not grup:
            continue
        
        if isinstance(secenek_data, list):
            # Checkbox - çoklu seçim
            for sec in secenek_data:
                secenek = BuilderSecenek.query.filter_by(id=sec['optionId'], grup_id=grup.id).first()
                if secenek and secenek.durum:
                    secenek_detaylari.append({
                        'secenek_adi': secenek.ad,
                        'grup_adi': grup.isim,
                        'fiyat': secenek.fiyat_farki
                    })
                    toplam_fiyat += secenek.fiyat_farki
        else:
            # Radio - tek seçim
            secenek = BuilderSecenek.query.filter_by(id=secenek_data['optionId'], grup_id=grup.id).first()
            if secenek and secenek.durum:
                secenek_detaylari.append({
                    'secenek_adi': secenek.ad,
                    'grup_adi': grup.isim,
                    'fiyat': secenek.fiyat_farki
                })
                toplam_fiyat += secenek.fiyat_farki
    
    toplam_fiyat *= miktar
    
    # Session'a siparişi ekle (basit sepet implementasyonu)
    sepet_key = f'sepet_{slug}'
    sepet = session.get(sepet_key, [])
    
    sepet_item = {
        'urun_id': urun.id,
        'urun_adi': urun.isim,
        'urun_fiyati': urun.fiyat,
        'miktar': miktar,
        'secenekler': secenek_detaylari,
        'detay_toplam': toplam_fiyat
    }
    
    sepet.append(sepet_item)
    session[sepet_key] = sepet
    
    return jsonify({'ok': True, 'message': 'Sipariş eklendi', 'toplam_fiyat': toplam_fiyat})


@app.route('/r/<slug>/kitchen')
@login_required
def t_kitchen(slug, tenant, me):
    siparisler = Siparis.query.filter_by(tenant_id=tenant.id).order_by(Siparis.created_at.desc()).all()
    return render_template('tenant/kitchen.html', tenant=tenant, me=me, siparisler=siparisler)


@app.route('/r/<slug>/yazicilar')
@login_required
def t_yazicilar(slug, tenant, me):
    yazicilar = Yazici.query.filter_by(tenant_id=tenant.id).order_by(Yazici.id).all()
    return render_template('tenant/yazicilar.html', tenant=tenant, me=me, yazicilar=yazicilar)


@app.route('/r/<slug>/yazici_ekle', methods=['POST'])
@login_required
def t_yazici_ekle(slug, tenant, me):
    adi = request.form.get('adi', '').strip()
    ip_adresi = request.form.get('ip_adresi', '').strip()
    port = request.form.get('port', '9100')
    varsayilan = request.form.get('varsayilan') == 'on'
    
    if not adi or not ip_adresi:
        err('Yazıcı adı ve IP adresi gerekli.')
        return redirect(url_for('t_yazicilar', slug=slug))
    
    # Varsayılan yazıcı varsa, varsayılanı kaldır
    if varsayilan:
        Yazici.query.filter_by(tenant_id=tenant.id, varsayilan=True).update({'varsayilan': False})
    
    yeni_yazici = Yazici(
        tenant_id=tenant.id,
        adi=adi,
        ip_adresi=ip_adresi,
        port=int(port),
        varsayilan=varsayilan,
        durum=True
    )
    db.session.add(yeni_yazici)
    db.session.commit()
    
    ok('Yazıcı eklendi.')
    return redirect(url_for('t_yazicilar', slug=slug))


@app.route('/r/<slug>/yazici_duzenle/<int:yazici_id>', methods=['POST'])
@login_required
def t_yazici_duzenle(slug, tenant, me, yazici_id):
    yazici = Yazici.query.filter_by(id=yazici_id, tenant_id=tenant.id).first_or_404()
    
    yazici.adi = request.form.get('adi', '').strip()
    yazici.ip_adresi = request.form.get('ip_adresi', '').strip()
    yazici.port = int(request.form.get('port', '9100'))
    yazici.varsayilan = request.form.get('varsayilan') == 'on'
    
    # Varsayılan yazıcı varsa, varsayılanı kaldır
    if yazici.varsayilan:
        Yazici.query.filter_by(tenant_id=tenant.id, varsayilan=True).filter(Yazici.id != yazici_id).update({'varsayilan': False})
    
    db.session.commit()
    
    ok('Yazıcı güncellendi.')
    return redirect(url_for('t_yazicilar', slug=slug))


@app.route('/r/<slug>/yazici_durum/<int:yazici_id>')
@login_required
def t_yazici_durum(slug, tenant, me, yazici_id):
    yazici = Yazici.query.filter_by(id=yazici_id, tenant_id=tenant.id).first_or_404()
    yazici.durum = not yazici.durum
    db.session.commit()
    
    durum = 'aktif' if yazici.durum else 'pasif'
    ok(f'Yazıcı {durum} yapıldı.')
    return redirect(url_for('t_yazicilar', slug=slug))


@app.route('/r/<slug>/yazici_sil/<int:yazici_id>')
@login_required
def t_yazici_sil(slug, tenant, me, yazici_id):
    yazici = Yazici.query.filter_by(id=yazici_id, tenant_id=tenant.id).first_or_404()
    db.session.delete(yazici)
    db.session.commit()
    
    ok('Yazıcı silindi.')
    return redirect(url_for('t_yazicilar', slug=slug))


def generate_escpos_receipt(siparis, tenant):
    """ESC/POS formatında fiş oluştur"""
    lines = []
    
    # Başlık
    lines.append('\x1b\x40')  # Initialize
    lines.append('\x1b\x61\x01')  # Center align
    lines.append(f'{tenant.restoran_adi}\n')
    lines.append('\x1b\x61\x00')  # Left align
    lines.append(f'Sipariş #{siparis.id}\n')
    lines.append(f'{siparis.created_at.strftime("%d.%m.%Y %H:%M")}\n')
    lines.append('-' * 32 + '\n')
    
    # Müşteri bilgisi
    if siparis.masa_no:
        lines.append(f'Masa: {siparis.masa_no}\n')
    if siparis.musteri_adi:
        lines.append(f'Müşteri: {siparis.musteri_adi}\n')
    lines.append('-' * 32 + '\n')
    
    # Ürünler
    lines.append('ÜRÜNLER\n')
    lines.append('-' * 32 + '\n')
    
    for detay in siparis.detaylar:
        lines.append(f'{detay.miktar}x {detay.urun_adi}\n')
        if detay.secenekler:
            for secenek in detay.secenekler:
                lines.append(f'  + {secenek.grup_adi}: {secenek.secenek_adi}\n')
        lines.append(f'  {detay.detay_toplam:.2f} TL\n')
        lines.append('\n')
    
    # Toplam
    lines.append('-' * 32 + '\n')
    lines.append(f'TOPLAM: {siparis.toplam_tutar:.2f} TL\n')
    lines.append('-' * 32 + '\n')
    
    # Not
    if siparis.siparis_notu:
        lines.append(f'NOT: {siparis.siparis_notu}\n')
        lines.append('-' * 32 + '\n')
    
    # Footer
    lines.append('\x1b\x61\x01')  # Center align
    lines.append('Afiyet Olsun!\n')
    lines.append('\n' * 3)
    lines.append('\x1d\x56\x00')  # Cut paper
    
    return ''.join(lines)


@app.route('/r/<slug>/test_yazdir/<int:yazici_id>')
@login_required
def t_test_yazdir(slug, tenant, me, yazici_id):
    yazici = Yazici.query.filter_by(id=yazici_id, tenant_id=tenant.id).first_or_404()
    
    try:
        # Test fişi oluştur
        test_receipt = f"""{tenant.restoran_adi}
TEST YAZDIRMA
{'-' * 32}
Bu bir test yazdırmasıdır.
Yazıcı: {yazici.adi}
IP: {yazici.ip_adresi}
Port: {yazici.port}
{'-' * 32}
"""
        # Yazıcıya gönder (basit socket bağlantısı)
        import socket
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(5)
        sock.connect((yazici.ip_adresi, yazici.port))
        sock.send(test_receipt.encode('utf-8'))
        sock.close()
        
        ok('Test yazdırıldı.')
    except Exception as e:
        err(f'Yazdırma hatası: {str(e)}')
    
    return redirect(url_for('t_yazicilar', slug=slug))


@app.route('/r/<slug>/kitchen/siparis_durum/<int:siparis_id>/<string:yeni_durum>')
@login_required
def t_siparis_durum(slug, tenant, me, siparis_id, yeni_durum):
    siparis = Siparis.query.filter_by(id=siparis_id, tenant_id=tenant.id).first_or_404()
    
    gecerli_durumlar = ['bekliyor', 'hazirlaniyor', 'hazir', 'teslim_edildi', 'iptal']
    if yeni_durum not in gecerli_durumlar:
        return jsonify({'ok': False, 'error': 'Geçersiz durum'}), 400
    
    eski_durum = siparis.durum
    siparis.durum = yeni_durum
    db.session.commit()
    
    # WebSocket ile bildirim gönder
    socketio.emit('siparis_durum_degisti', {
        'siparis_id': siparis.id,
        'eski_durum': eski_durum,
        'yeni_durum': yeni_durum,
        'tenant_slug': slug
    }, room=f'kitchen_{slug}')
    
    return jsonify({'ok': True, 'message': 'Durum güncellendi'})


# WebSocket Event Handlers
@socketio.on('join_kitchen')
def on_join_kitchen(data):
    slug = data.get('slug')
    if slug:
        join_room(f'kitchen_{slug}')
        emit('joined_kitchen', {'slug': slug})


@socketio.on('leave_kitchen')
def on_leave_kitchen(data):
    slug = data.get('slug')
    if slug:
        leave_room(f'kitchen_{slug}')
        emit('left_kitchen', {'slug': slug})


@app.route('/r/<slug>/urun_goruntule/<int:uid>', methods=['POST'])
def urun_goruntule(slug, uid):
    tenant = Tenant.query.filter_by(slug=slug, aktif=True).first_or_404()
    urun = Urun.query.filter_by(id=uid, tenant_id=tenant.id).first()
    if urun:
        urun.goruntuleme = (urun.goruntuleme or 0) + 1
        db.session.commit()
    return '', 204


# ══════════════════════════════════════════════
#  TENANT LOGIN/LOGOUT
# ══════════════════════════════════════════════
@app.route('/r/<slug>/admin/login', methods=['GET','POST'])
def t_login(slug):
    tenant = Tenant.query.filter_by(slug=slug, aktif=True).first_or_404()
    if request.method == 'POST':
        u = Kullanici.query.filter_by(
            tenant_id=tenant.id, username=clean(request.form.get('username'))).first()
        if u and u.check_password(request.form.get('password','')):
            session[f't_{slug}'] = u.id
            ok('Giriş başarılı.')
            return redirect(url_for('t_admin', slug=slug))
        err('Hatalı giriş.')
    return render_template('tenant/login.html', tenant=tenant)


@app.route('/r/<slug>/admin/logout')
def t_logout(slug):
    session.pop(f't_{slug}', None)
    return redirect(url_for('t_login', slug=slug))


# ══════════════════════════════════════════════
#  TENANT ADMİN PANELİ
# ══════════════════════════════════════════════
@app.route('/r/<slug>/admin')
@login_required
def t_admin(slug, tenant, me):
    kats  = Kategori.query.filter_by(tenant_id=tenant.id)\
                          .order_by(Kategori.sira, Kategori.id.desc()).all()
    uruns = Urun.query.filter_by(tenant_id=tenant.id).order_by(Urun.sira, Urun.id.desc()).all()
    users = Kullanici.query.filter_by(tenant_id=tenant.id).all()
    qrs   = QRCodeItem.query.filter_by(tenant_id=tenant.id).order_by(QRCodeItem.id.desc()).all()
    builder_gruplar = BuilderGrup.query.filter_by(tenant_id=tenant.id).order_by(BuilderGrup.sira, BuilderGrup.id.desc()).all()
    port  = request.host.split(':')[1] if ':' in request.host else '5000'
    local = f'http://{get_ip()}:{port}/r/{slug}/'
    return render_template('tenant/admin.html',
        tenant=tenant, me=me,
        kategoriler=kats, urunler=uruns,
        kullanicilar=users, qrcodes=qrs, builder_gruplar=builder_gruplar, local_url=local,
        standard_allergens=STANDARD_ALLERGENS)


@app.route('/r/<slug>/admin/basili-menu')
@login_required
def t_basili_menu(slug, tenant, me):
    catalog = get_menu_data(slug)
    return render_template(
        'tenant/basili_menu.html',
        tenant=tenant,
        categories=catalog['categories'],
        has_products=bool(catalog['products']),
        show_descriptions=request.args.get('aciklama') == '1',
        show_photos=request.args.get('fotograf') == '1',
        format_try=format_try,
    )


# ── Ayarlar ──
@app.route('/r/<slug>/admin/ayarlar', methods=['POST'])
@login_required
def t_ayarlar(slug, tenant, me):
    back = redirect(url_for('t_admin', slug=slug) + '#ayarlar')
    f = request.form
    try:
        tenant.restoran_adi    = _fit(Tenant, 'restoran_adi', clean(f.get('restoran_adi'), tenant.restoran_adi))
        tenant.restoran_adi_en = _fit(Tenant, 'restoran_adi_en', clean(f.get('restoran_adi_en')))
        tenant.whatsapp        = _fit(Tenant, 'whatsapp', clean(f.get('whatsapp')))
        tenant.instagram       = _fit(Tenant, 'instagram', clean(f.get('instagram')))
        tenant.konum_url       = _fit(Tenant, 'konum_url', clean(f.get('konum_url')))
        tenant.wifi_sifresi    = _fit(Tenant, 'wifi_sifresi', clean(f.get('wifi_sifresi')))
        tenant.splash_text     = _fit(Tenant, 'splash_text', clean(f.get('splash_text'), tenant.splash_text))
        tenant.acilis_saati    = normalize_time(f.get('acilis_saati'), tenant.acilis_saati or '10:00')
        tenant.kapanis_saati   = normalize_time(f.get('kapanis_saati'), tenant.kapanis_saati or '23:30')
        tema = f.get('tema', '').strip()
        if tema in ('amber', 'zeytin', 'gece'):
            tenant.tema = tema
        tenant.white_mod = bool(f.get('white_mod'))
        menu_mod = f.get('menu_modu', 'klasik')
        tenant.menu_modu = menu_mod if menu_mod in ('klasik', 'builder') else 'klasik'
        gorunum = f.get('menu_gorunum', 'liste')
        tenant.menu_gorunum = gorunum if gorunum in ('liste', 'grid') else 'liste'
        tenant.kdv_dahil = bool(f.get('kdv_dahil'))
        fee = parse_price(f.get('service_fee_percentage') or 0)
        tenant.service_fee_percentage = min(100.0, max(0.0, fee)) if fee is not None else 0.0
        secili = f.getlist('aktif_diller')
        if 'tr' not in secili:
            secili.insert(0, 'tr')  # Türkçe her zaman aktif
        tenant.aktif_diller = ','.join(s_ for s_ in secili if s_ in SUPPORTED_LANGS)

        logo_secildi   = bool(request.files.get('logo') and request.files['logo'].filename)
        banner_secildi = bool(request.files.get('banner') and request.files['banner'].filename)
        logo   = save_img(request.files.get('logo'),   slug, 'ayarlar')
        banner = save_img(request.files.get('banner'), slug, 'ayarlar')
        if logo:   tenant.logo   = logo
        if banner: tenant.banner = banner
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f'Ayarlar kaydetme hatası: {e}')
        err(f'Ayarlar kaydedilemedi: {e}')
        return back

    eksik = [ad for ad, secildi, yuklendi in (('Logo', logo_secildi, logo), ('Banner', banner_secildi, banner))
             if secildi and not yuklendi]
    if eksik:
        err('Ayarlar kaydedildi ancak yüklenemeyen görsel: ' + ', '.join(eksik) + ' (nedeni yukarıda).')
    else:
        ok('Ayarlar kaydedildi.' + (' Logo güncellendi.' if logo else '') + (' Banner güncellendi.' if banner else ''))
    return back


@app.route('/r/<slug>/admin/gorsel_kaldir', methods=['POST'])
@login_required
def t_gorsel_kaldir(slug, tenant, me):
    data = request.get_json(silent=True) or {}
    gorsel_tipi = data.get('type', '')
    if gorsel_tipi not in ('logo', 'banner'):
        return jsonify({'ok': False, 'error': 'Geçersiz görsel tipi'}), 400
    eski = getattr(tenant, gorsel_tipi)
    setattr(tenant, gorsel_tipi, '')
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 500
    delete_stored_image(eski, slug, 'ayarlar')
    return jsonify({'ok': True})


@app.route('/r/<slug>/admin/add_builder_examples', methods=['POST'])
def add_builder_examples(slug):
    """Builder grupları için örnek veriler ekle (demo için)"""
    from flask import jsonify, session
    from functools import wraps

    # Custom login check that returns JSON instead of redirect
    def login_required_json(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if 'user_id' not in session:
                return jsonify({'ok': False, 'error': 'Oturum süresi doldu, lütfen tekrar giriş yapın'}), 401
            return f(*args, **kwargs)
        return decorated_function

    @login_required_json
    def _add_builder_examples(slug, tenant, me):
        try:
            # Mevcut builder gruplarını temizle
            BuilderSecenek.query.filter(BuilderSecenek.grup_id.in_(
                db.session.query(BuilderGrup.id).filter_by(tenant_id=tenant.id)
            )).delete(synchronize_session=False)
            BuilderGrup.query.filter_by(tenant_id=tenant.id).delete(synchronize_session=False)
            db.session.commit()

            # Örnek Builder Grupları
            builder_gruplar = [
                {
                    'ad': 'Boy',
                    'ad_en': 'Size',
                    'secenekler': [
                        {'ad': 'Küçük', 'ad_en': 'Small', 'fiyat_farki': 0, 'varsayilan': True},
                        {'ad': 'Orta', 'ad_en': 'Medium', 'fiyat_farki': 15, 'varsayilan': False},
                        {'ad': 'Büyük', 'ad_en': 'Large', 'fiyat_farki': 25, 'varsayilan': False},
                    ]
                },
                {
                    'ad': 'Protein',
                    'ad_en': 'Protein',
                    'secenekler': [
                        {'ad': 'Tavuk', 'ad_en': 'Chicken', 'fiyat_farki': 0, 'varsayilan': True},
                        {'ad': 'Kırmızı Et', 'ad_en': 'Beef', 'fiyat_farki': 20, 'varsayilan': False},
                        {'ad': 'Kajun Tavuk', 'ad_en': 'Cajun Chicken', 'fiyat_farki': 15, 'varsayilan': False},
                        {'ad': 'Izgara Somon', 'ad_en': 'Grilled Salmon', 'fiyat_farki': 35, 'varsayilan': False},
                    ]
                },
                {
                    'ad': 'Garnitür',
                    'ad_en': 'Garnish',
                    'secenekler': [
                        {'ad': 'Pirinç', 'ad_en': 'Rice', 'fiyat_farki': 0, 'varsayilan': True},
                        {'ad': 'Bulgur', 'ad_en': 'Bulgur', 'fiyat_farki': 5, 'varsayilan': False},
                        {'ad': 'Makarna', 'ad_en': 'Pasta', 'fiyat_farki': 5, 'varsayilan': False},
                        {'ad': 'Patates Kızartması', 'ad_en': 'French Fries', 'fiyat_farki': 10, 'varsayilan': False},
                    ]
                },
                {
                    'ad': 'Ekstra Malzeme',
                    'ad_en': 'Extra Toppings',
                    'secenekler': [
                        {'ad': 'Ekstra Peynir', 'ad_en': 'Extra Cheese', 'fiyat_farki': 10, 'varsayilan': False},
                        {'ad': 'Ekstra Sos', 'ad_en': 'Extra Sauce', 'fiyat_farki': 5, 'varsayilan': False},
                        {'ad': 'Avokado', 'ad_en': 'Avocado', 'fiyat_farki': 15, 'varsayilan': False},
                        {'ad': 'Yumurta', 'ad_en': 'Egg', 'fiyat_farki': 8, 'varsayilan': False},
                    ]
                },
                {
                    'ad': 'Sos',
                    'ad_en': 'Sauce',
                    'secenekler': [
                        {'ad': 'Barbekü', 'ad_en': 'BBQ', 'fiyat_farki': 0, 'varsayilan': True},
                        {'ad': 'Acı Sos', 'ad_en': 'Hot Sauce', 'fiyat_farki': 0, 'varsayilan': False},
                        {'ad': 'Ranch', 'ad_en': 'Ranch', 'fiyat_farki': 0, 'varsayilan': False},
                        {'ad': 'Sarımsaklı Yoğurt', 'ad_en': 'Garlic Yogurt', 'fiyat_farki': 5, 'varsayilan': False},
                    ]
                }
            ]

            # Yeni builder grupları ekle
            for grup_data in builder_gruplar:
                grup = BuilderGrup(
                    tenant_id=tenant.id,
                    ad=grup_data['ad'],
                    ad_en=grup_data['ad_en'],
                    zorunlu=False,
                    coklu_secim=False,
                    sira=0,
                    durum=True
                )
                db.session.add(grup)
                db.session.flush()

                for sec_data in grup_data['secenekler']:
                    secenek = BuilderSecenek(
                        grup_id=grup.id,
                        ad=sec_data['ad'],
                        ad_en=sec_data['ad_en'],
                        fiyat_farki=sec_data['fiyat_farki'],
                        resim='',
                        varsayilan=sec_data['varsayilan'],
                        sira=0,
                        durum=True
                    )
                    db.session.add(secenek)

            db.session.commit()
            return jsonify({'ok': True, 'message': f'{len(builder_gruplar)} builder grubu eklendi'})
        except Exception as e:
            db.session.rollback()
            return jsonify({'ok': False, 'error': str(e)}), 500

    # Get tenant and user
    tenant = Tenant.query.filter_by(slug=slug).first()
    if not tenant:
        return jsonify({'ok': False, 'error': 'Tenant bulunamadı'}), 404

    # Flask-Login uses '_user_id' key
    user_id = session.get('_user_id') or session.get('user_id')
    if not user_id:
        return jsonify({'ok': False, 'error': 'Oturum süresi doldu, lütfen tekrar giriş yapın'}), 401

    me = Kullanici.query.filter_by(id=user_id, tenant_id=tenant.id).first()
    if not me:
        return jsonify({'ok': False, 'error': 'Kullanıcı bulunamadı'}), 404

    return _add_builder_examples(slug, tenant, me)


# ── Kategoriler ──
@app.route('/r/<slug>/admin/kat_ekle', methods=['POST'])
@login_required
def t_kat_ekle(slug, tenant, me):
    back = redirect(url_for('t_admin', slug=slug) + '#kategoriler')
    isim = _fit(Kategori, 'isim', clean(request.form.get('isim')))
    if not isim:
        err('Ad zorunludur.'); return back
    if Kategori.query.filter(Kategori.tenant_id == tenant.id,
                             db.func.lower(Kategori.isim) == isim.lower()).first():
        err('Bu isimde bir kategori zaten var.'); return back
    try:
        r_sec = bool(request.files.get('resim') and request.files['resim'].filename)
        b_sec = bool(request.files.get('banner') and request.files['banner'].filename)
        resim  = save_img(request.files.get('resim'),  slug, 'kategoriler')
        banner = save_img(request.files.get('banner'), slug, 'kategoriler')
        db.session.add(Kategori(tenant_id=tenant.id, isim=isim,
            isim_en=_fit(Kategori, 'isim_en', clean(request.form.get('isim_en'), isim)),
            resim=resim or '', banner=banner or '', durum=True))
        db.session.commit()
        if (r_sec and not resim) or (b_sec and not banner):
            err('Kategori eklendi ancak görsel yüklenemedi (nedeni yukarıda).')
        else:
            ok('Kategori eklendi.')
    except Exception as e:
        db.session.rollback(); print(f'Kategori ekleme hatası: {e}')
        err(f'Kategori eklenemedi: {e}')
    return back


@app.route('/r/<slug>/admin/kat_duzenle/<int:kid>', methods=['POST'])
@login_required
def t_kat_duzenle(slug, tenant, me, kid):
    back = redirect(url_for('t_admin', slug=slug) + '#kategoriler')
    k = Kategori.query.filter_by(id=kid, tenant_id=tenant.id).first_or_404()
    yeni_isim = _fit(Kategori, 'isim', clean(request.form.get('isim'), k.isim))
    if yeni_isim.lower() != (k.isim or '').lower() and Kategori.query.filter(
            Kategori.tenant_id == tenant.id, Kategori.id != k.id,
            db.func.lower(Kategori.isim) == yeni_isim.lower()).first():
        err('Bu isimde başka bir kategori var, güncellenmedi.'); return back
    try:
        k.isim = yeni_isim
        if 'isim_en' in request.form:
            k.isim_en = _fit(Kategori, 'isim_en', clean(request.form.get('isim_en'), yeni_isim))
        r_sec = bool(request.files.get('resim') and request.files['resim'].filename)
        b_sec = bool(request.files.get('banner') and request.files['banner'].filename)
        yeni        = save_img(request.files.get('resim'),  slug, 'kategoriler')
        yeni_banner = save_img(request.files.get('banner'), slug, 'kategoriler')
        if yeni:        k.resim  = yeni
        if yeni_banner: k.banner = yeni_banner
        db.session.commit()
        if (r_sec and not yeni) or (b_sec and not yeni_banner):
            err('Kategori güncellendi ancak görsel yüklenemedi (nedeni yukarıda).')
        else:
            ok('Güncellendi.')
    except Exception as e:
        db.session.rollback(); print(f'Kategori güncelleme hatası: {e}')
        err(f'Kategori güncellenemedi: {e}')
    return back


@app.route('/r/<slug>/admin/kat_durum/<int:kid>')
@login_required
def t_kat_durum(slug, tenant, me, kid):
    k = Kategori.query.filter_by(id=kid, tenant_id=tenant.id).first_or_404()
    try:
        k.durum = not k.durum; db.session.commit(); ok('Güncellendi.')
    except Exception as e:
        db.session.rollback(); err(f'Güncellenemedi: {e}')
    return redirect(url_for('t_admin', slug=slug) + '#kategoriler')


@app.route('/r/<slug>/admin/kat_sil/<int:kid>')
@login_required
def t_kat_sil(slug, tenant, me, kid):
    k = Kategori.query.filter_by(id=kid, tenant_id=tenant.id).first_or_404()
    n = Urun.query.filter_by(kategori_id=k.id, tenant_id=tenant.id).count()
    if n:
        # Veri kaybını önle: ürünlü kategori sessizce silinmez
        err(f'"{k.isim}" kategorisinde {n} ürün var, silinmedi. Önce ürünleri başka kategoriye taşıyın '
            f'veya silin (ya da kategoriyi pasif yapın).')
    else:
        try:
            db.session.delete(k); db.session.commit(); ok('Silindi.')
        except Exception as e:
            db.session.rollback(); err(f'Kategori silinemedi: {e}')
    return redirect(url_for('t_admin', slug=slug) + '#kategoriler')


@app.route('/r/<slug>/admin/ai_cevir', methods=['POST'])
@login_required
def t_ai_cevir(slug, tenant, me):
    import json, re
    from flask import jsonify
    data        = request.get_json(silent=True) or {}
    isim        = (data.get('isim') or '').strip()
    aciklama    = (data.get('aciklama') or '').strip()
    diller      = [d for d in (data.get('diller') or []) if d != 'tr']

    if not isim or not diller:
        return jsonify({'error': 'Eksik veri'}), 400

    lang_names = {
        'en': 'English', 'ru': 'Russian', 'it': 'Italian',
        'de': 'German',  'fr': 'French',  'ar': 'Arabic', 'zh': 'Chinese'
    }
    target_list = ', '.join(f"{d} ({lang_names[d]})" for d in diller if d in lang_names)

    prompt = (
        f"You are a restaurant menu translator. Detect the language of the product name and translate to: {target_list}.\n"
        f"Product name: \"{isim}\"\n"
        + (f"Description: \"{aciklama}\"\n" if aciklama else '')
        + "Rules:\n"
        "- If the name is already English (like Pizza, Burger, Cola), still provide all requested translations\n"
        "- Keep brand names as-is (Coca-Cola, Sprite etc)\n"
        "- Make translations sound natural and appetizing\n"
        "- If description is empty, set aciklama to empty string\n"
        "Respond ONLY with valid JSON, no extra text:\n"
        '{"en":{"isim":"...","aciklama":"..."},"ru":{"isim":"...","aciklama":"..."}}'
    )

    api_key = os.environ.get('ANTHROPIC_API_KEY', '')
    if not api_key:
        return jsonify({'error': 'ANTHROPIC_API_KEY tanımlı değil. Vercel > Settings > Environment Variables bölümüne ekleyip yeniden deploy edin.'}), 500

    try:
        resp = http_req.post(
            'https://api.anthropic.com/v1/messages',
            headers={
                'x-api-key': api_key,
                'anthropic-version': '2023-06-01',
                'content-type': 'application/json',
            },
            json={
                'model': os.environ.get('TRANSLATE_MODEL', 'claude-haiku-4-5-20251001'),
                'max_tokens': 800,
                'messages': [{'role': 'user', 'content': prompt}]
            },
            timeout=9 if IS_VERCEL else 25      # Vercel fonksiyon süre sınırına takılmasın
        )
        resp.raise_for_status()
        raw  = resp.json()['content'][0]['text']
        m    = re.search(r'\{[\s\S]*\}', raw)
        if not m:
            return jsonify({'error': 'Geçersiz yanıt'}), 500
        return jsonify(json.loads(m.group()))
    except http_req.exceptions.Timeout:
        return jsonify({'error': 'Çeviri servisi zamanında yanıt vermedi, tekrar deneyin.'}), 504
    except Exception as e:
        return jsonify({'error': f'Çeviri hatası: {e}'}), 500
# ─────────────────────────────────────────────────────────

def _form_text(name, limit=None):
    v = clean(request.form.get(name))
    return v[:limit] if limit else v


@app.route('/r/<slug>/admin/urun_ekle', methods=['POST'])
@login_required
def t_urun_ekle(slug, tenant, me):
    back  = redirect(url_for('t_admin', slug=slug) + '#urunler')
    isim  = _form_text('isim', 120)
    fiyat = parse_price(request.form.get('fiyat'))
    kid   = parse_int(request.form.get('kategori_id'), None)
    if not isim:
        err('Ürün adı zorunludur.'); return back
    if fiyat is None or fiyat < 0:
        err('Fiyat geçersiz. Örnek: 400 veya 400,50 veya 400.50'); return back
    if kid is None:
        err('Lütfen bir kategori seçin.'); return back
    kat = Kategori.query.filter_by(id=kid, tenant_id=tenant.id).first()
    if not kat:
        err('Geçersiz kategori.'); return back

    try:
        gorsel_secildi = bool(request.files.get('resim') and request.files['resim'].filename)
        resim = save_img(request.files.get('resim'), slug, 'urunler')
        urun_tip = request.form.get('urun_tipi', 'standart')
        urun = Urun(
            tenant_id=tenant.id, kategori_id=kat.id,
            isim=isim,
            isim_en=_form_text('isim_en', 120) or isim,
            isim_ru=_form_text('isim_ru', 120), isim_it=_form_text('isim_it', 120),
            isim_de=_form_text('isim_de', 120), isim_fr=_form_text('isim_fr', 120),
            fiyat=fiyat,
            aciklama=_form_text('aciklama'),    aciklama_en=_form_text('aciklama_en'),
            aciklama_ru=_form_text('aciklama_ru'), aciklama_it=_form_text('aciklama_it'),
            aciklama_de=_form_text('aciklama_de'), aciklama_fr=_form_text('aciklama_fr'),
            resim=resim or '', durum=True,
            one_cikan=bool(request.form.get('one_cikan')),
            badge_yeni=bool(request.form.get('badge_yeni')),
            badge_populer=bool(request.form.get('badge_populer')),
            badge_acili=bool(request.form.get('badge_acili')),
            aci_seviyesi=parse_int(request.form.get('aci_seviyesi'), 2, 0, 5),
            urun_tipi=urun_tip if urun_tip in ('standart', 'builder') else 'standart',
        )
        apply_legal_product_fields(urun)
        db.session.add(urun)
        stamp_price_update(tenant)
        db.session.commit()
        if gorsel_secildi and not resim:
            err('Ürün eklendi ancak görsel yüklenemedi (yukarıdaki hataya bakın).')
        else:
            ok('Ürün eklendi.')
    except Exception as e:
        db.session.rollback()
        print(f'Ürün ekleme hatası: {e}')
        err(f'Ürün kaydedilemedi: {e}')
    return back


@app.route('/r/<slug>/admin/urun_duzenle/<int:uid>', methods=['POST'])
@login_required
def t_urun_duzenle(slug, tenant, me, uid):
    back = redirect(url_for('t_admin', slug=slug) + '#urunler')
    u = Urun.query.filter_by(id=uid, tenant_id=tenant.id).first_or_404()

    # 1) Önce doğrula: hata varsa HİÇBİR alanı değiştirme ve kullanıcıya söyle
    fiyat_ham = (request.form.get('fiyat') or '').strip()
    fiyat = parse_price(fiyat_ham) if fiyat_ham else None
    if fiyat_ham and (fiyat is None or fiyat < 0):
        err('Fiyat geçersiz, ürün güncellenmedi. Örnek: 400 veya 400,50 veya 400.50'); return back
    yeni_kat = None
    if request.form.get('kategori_id'):
        kid = parse_int(request.form.get('kategori_id'), None)
        yeni_kat = Kategori.query.filter_by(id=kid, tenant_id=tenant.id).first() if kid is not None else None
        if not yeni_kat:
            err('Geçersiz kategori, ürün güncellenmedi.'); return back

    # 2) Uygula
    try:
        onceki_fiyat = u.fiyat
        u.isim = _form_text('isim', 120) or u.isim
        for alan in ('isim_en', 'isim_ru', 'isim_it', 'isim_de', 'isim_fr'):
            if alan in request.form: setattr(u, alan, _form_text(alan, 120))
        for alan in ('aciklama', 'aciklama_en', 'aciklama_ru', 'aciklama_it', 'aciklama_de', 'aciklama_fr'):
            if alan in request.form: setattr(u, alan, _form_text(alan))
        urun_tip = request.form.get('urun_tipi', u.urun_tipi or 'standart')
        u.urun_tipi = urun_tip if urun_tip in ('standart', 'builder') else 'standart'
        u.one_cikan     = bool(request.form.get('one_cikan'))
        u.badge_yeni    = bool(request.form.get('badge_yeni'))
        u.badge_populer = bool(request.form.get('badge_populer'))
        u.badge_acili   = bool(request.form.get('badge_acili'))
        if 'aci_seviyesi' in request.form:
            u.aci_seviyesi = parse_int(request.form.get('aci_seviyesi'), 2, 0, 5)
        apply_legal_product_fields(u)
        if fiyat is not None:
            u.fiyat = fiyat
        if yeni_kat:
            u.kategori_id = yeni_kat.id
        gorsel_secildi = bool(request.files.get('resim') and request.files['resim'].filename)
        yeni = save_img(request.files.get('resim'), slug, 'urunler')
        if yeni:
            u.resim = yeni
        if fiyat is not None and onceki_fiyat != fiyat:
            stamp_price_update(tenant)
        db.session.commit()
        if gorsel_secildi and not yeni:
            err('Ürün güncellendi ancak görsel yüklenemedi (yukarıdaki hataya bakın).')
        else:
            ok('Güncellendi.')
    except Exception as e:
        db.session.rollback()
        print(f'Ürün güncelleme hatası: {e}')
        err(f'Ürün güncellenemedi: {e}')
    return back


@app.route('/r/<slug>/admin/urun_durum/<int:uid>')
@login_required
def t_urun_durum(slug, tenant, me, uid):
    u = Urun.query.filter_by(id=uid, tenant_id=tenant.id).first_or_404()
    try:
        u.durum = not u.durum; db.session.commit(); ok('Güncellendi.')
    except Exception as e:
        db.session.rollback(); err(f'Güncellenemedi: {e}')
    return redirect(url_for('t_admin', slug=slug) + '#urunler')


@app.route('/r/<slug>/admin/urun_one/<int:uid>')
@login_required
def t_urun_one(slug, tenant, me, uid):
    u = Urun.query.filter_by(id=uid, tenant_id=tenant.id).first_or_404()
    try:
        u.one_cikan = not u.one_cikan; db.session.commit(); ok('Güncellendi.')
    except Exception as e:
        db.session.rollback(); err(f'Güncellenemedi: {e}')
    return redirect(url_for('t_admin', slug=slug) + '#urunler')


@app.route('/r/<slug>/admin/urun_sil/<int:uid>')
@login_required
def t_urun_sil(slug, tenant, me, uid):
    u = Urun.query.filter_by(id=uid, tenant_id=tenant.id).first_or_404()
    db.session.delete(u); db.session.commit(); ok('Silindi.')
    return redirect(url_for('t_admin', slug=slug) + '#urunler')


@app.route('/r/<slug>/admin/gorsel_indir', methods=['POST'])
@login_required
def t_gorsel_indir(slug, tenant, me):
    try:
        from food_photos import sync_restaurant_photos
        stats = sync_restaurant_photos(tenant, db, force=True)
        ok(f"{stats['products_ok']} urun + {stats['categories_ok']} kategori gorseli indirildi.")
        if stats['products_fail'] or stats['categories_fail']:
            err(f"{stats['products_fail']} urun, {stats['categories_fail']} kategori indirilemedi.")
    except Exception as e:
        db.session.rollback()
        err(f'Görsel indirme çalışmadı: {e} (Vercel\'de yerel diske yazan modüller çalışmaz.)')
    return redirect(url_for('t_admin', slug=slug) + '#urunler')


# ─── Builder Gruplar ───
@app.route('/r/<slug>/admin/builder_grup_ekle', methods=['POST'])
@login_required
def t_builder_grup_ekle(slug, tenant, me):
    isim = clean(request.form.get('isim'))
    if not isim:
        err('Grup adı zorunlu.')
        return redirect(url_for('t_admin', slug=slug) + '#builder')
    
    urun_id = request.form.get('urun_id')
    urun_id = int(urun_id) if urun_id else None
    
    grup = BuilderGrup(
        tenant_id=tenant.id,
        urun_id=urun_id,
        isim=isim,
        isim_en=clean(request.form.get('isim_en')),
        aciklama=clean(request.form.get('aciklama')),
        ikon=clean(request.form.get('ikon')),
        sira=int(request.form.get('sira') or 0),
        zorunlu=bool(request.form.get('zorunlu')),
        min_secim=int(request.form.get('min_secim') or 0),
        max_secim=int(request.form.get('max_secim') or 1),
        secim_tipi=request.form.get('secim_tipi', 'radio'),
        Gorsel_goster=bool(request.form.get(' Gorsel_goster')),
        fiyat_goster=bool(request.form.get('fiyat_goster')),
        durum=True
    )
    db.session.add(grup)
    db.session.commit()
    ok('Builder grubu eklendi.')
    return redirect(url_for('t_admin', slug=slug) + '#builder')


@app.route('/r/<slug>/admin/builder_grup_duzenle/<int:gid>', methods=['POST'])
@login_required
def t_builder_grup_duzenle(slug, tenant, me, gid):
    grup = BuilderGrup.query.filter_by(id=gid, tenant_id=tenant.id).first_or_404()
    
    urun_id = request.form.get('urun_id')
    grup.urun_id = int(urun_id) if urun_id else None
    grup.isim = clean(request.form.get('isim'))
    grup.isim_en = clean(request.form.get('isim_en'))
    grup.aciklama = clean(request.form.get('aciklama'))
    grup.ikon = clean(request.form.get('ikon'))
    grup.sira = int(request.form.get('sira') or 0)
    grup.zorunlu = bool(request.form.get('zorunlu'))
    grup.min_secim = int(request.form.get('min_secim') or 0)
    grup.max_secim = int(request.form.get('max_secim') or 1)
    grup.secim_tipi = request.form.get('secim_tipi', 'radio')
    grup.Gorsel_goster = bool(request.form.get(' Gorsel_goster'))
    grup.fiyat_goster = bool(request.form.get('fiyat_goster'))
    
    db.session.commit()
    ok('Builder grubu güncellendi.')
    return redirect(url_for('t_admin', slug=slug) + '#builder')


@app.route('/r/<slug>/admin/builder_grup_durum/<int:gid>')
@login_required
def t_builder_grup_durum(slug, tenant, me, gid):
    grup = BuilderGrup.query.filter_by(id=gid, tenant_id=tenant.id).first_or_404()
    grup.durum = not grup.durum
    db.session.commit()
    ok('Durum güncellendi.')
    return redirect(url_for('t_admin', slug=slug) + '#builder')


@app.route('/r/<slug>/admin/builder_grup_secenekleri/<int:gid>')
@login_required
def t_builder_grup_secenekleri(slug, tenant, me, gid):
    grup = BuilderGrup.query.filter_by(id=gid, tenant_id=tenant.id).first_or_404()
    secenekler = BuilderSecenek.query.filter_by(grup_id=gid).order_by(BuilderSecenek.sira, BuilderSecenek.id.desc()).all()
    return render_template('tenant/builder_secenekleri.html', tenant=tenant, me=me, grup=grup, secenekler=secenekler)


@app.route('/r/<slug>/admin/builder_secenek_ekle/<int:gid>', methods=['POST'])
@login_required
def t_builder_secenek_ekle(slug, tenant, me, gid):
    grup = BuilderGrup.query.filter_by(id=gid, tenant_id=tenant.id).first_or_404()
    ad = clean(request.form.get('ad'))
    if not ad:
        err('Seçenek adı zorunlu.')
        return redirect(url_for('t_builder_grup_secenekleri', slug=slug, gid=gid))
    
    secenek = BuilderSecenek(
        grup_id=gid,
        ad=ad,
        ad_en=clean(request.form.get('ad_en')),
        fiyat_farki=float(request.form.get('fiyat_farki') or 0),
        resim=clean(request.form.get('resim')),
        varsayilan=bool(request.form.get('varsayilan')),
        sira=int(request.form.get('sira') or 0),
        durum=True
    )
    db.session.add(secenek)
    db.session.commit()
    ok('Seçenek eklendi.')
    return redirect(url_for('t_builder_grup_secenekleri', slug=slug, gid=gid))


@app.route('/r/<slug>/admin/builder_secenek_duzenle/<int:sid>', methods=['POST'])
@login_required
def t_builder_secenek_duzenle(slug, tenant, me, sid):
    secenek = BuilderSecenek.query.filter_by(id=sid).first_or_404()
    grup = BuilderGrup.query.filter_by(id=secenek.grup_id, tenant_id=tenant.id).first_or_404()
    
    secenek.ad = clean(request.form.get('ad'))
    secenek.ad_en = clean(request.form.get('ad_en'))
    secenek.fiyat_farki = float(request.form.get('fiyat_farki') or 0)
    secenek.resim = clean(request.form.get('resim'))
    secenek.varsayilan = bool(request.form.get('varsayilan'))
    secenek.sira = int(request.form.get('sira') or 0)
    
    db.session.commit()
    ok('Seçenek güncellendi.')
    return redirect(url_for('t_builder_grup_secenekleri', slug=slug, gid=grup.id))


@app.route('/r/<slug>/admin/builder_secenek_durum/<int:sid>')
@login_required
def t_builder_secenek_durum(slug, tenant, me, sid):
    secenek = BuilderSecenek.query.filter_by(id=sid).first_or_404()
    grup = BuilderGrup.query.filter_by(id=secenek.grup_id, tenant_id=tenant.id).first_or_404()
    secenek.durum = not secenek.durum
    db.session.commit()
    ok('Durum güncellendi.')
    return redirect(url_for('t_builder_grup_secenekleri', slug=slug, gid=grup.id))


@app.route('/r/<slug>/admin/builder_secenek_sil/<int:sid>')
@login_required
def t_builder_secenek_sil(slug, tenant, me, sid):
    secenek = BuilderSecenek.query.filter_by(id=sid).first_or_404()
    grup = BuilderGrup.query.filter_by(id=secenek.grup_id, tenant_id=tenant.id).first_or_404()
    db.session.delete(secenek)
    db.session.commit()
    ok('Seçenek silindi.')
    return redirect(url_for('t_builder_grup_secenekleri', slug=slug, gid=grup.id))


# ── Excel Aktarım ──
EXCEL_URUN_SUTUNLARI = (
    'Kategori Adı', 'Ürün Adı (TR)', 'Ürün Adı (EN)', 'Fiyat',
    'Açıklama (TR)', 'Açıklama (EN)', 'Öne Çıkan(1/0)', 'Yeni(1/0)',
    'Popüler(1/0)', 'Acılı(1/0)', 'Acı Seviyesi (0–5)',
)


def excel_kategori_anahtari(ad):
    # Türkçe ve ASCII büyük harfli muhasebe çıktılarındaki İ/I farkını eşleştir.
    ad = normalize('NFC', ad).casefold().replace('ı', 'i').replace('\u0307', '')
    return ' '.join(ad.split())


@app.route('/r/<slug>/admin/excel_sablon')
@login_required
def t_excel_sablon(slug, tenant, me):
    kategoriler = Kategori.query.filter_by(tenant_id=tenant.id, durum=True).order_by(Kategori.sira, Kategori.isim).all()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Urunler'
    ws.append(EXCEL_URUN_SUTUNLARI)
    ws.freeze_panes = 'C2'
    ws.auto_filter.ref = 'A1:K1'

    rehber = wb.create_sheet('Ornek ve Rehber')
    rehber.append(EXCEL_URUN_SUTUNLARI)
    ornek_kategori = kategoriler[0].isim if kategoriler else 'Pideler'
    rehber.append([ornek_kategori, 'Kaşarlı Pide', 'Cheese Pide', 180.50,
                   'Fırında pişirilmiş kaşarlı pide', 'Oven-baked cheese pide', 0, 1, 0, 0, 0])
    rehber['A2'].data_type = 's'
    rehber['D2'].number_format = '#,##0.00'
    rehber.append([])
    rehber.append(['Aktarım adımları'])
    for metin in (
        '1. Muhasebe listenizden kategori, ürün adı ve satış fiyatını Urunler sekmesine kopyalayın.',
        '2. Kategori için A sütunundaki listeden seçim yapın. Her ürün ayrı satır olmalıdır.',
        '3. Kategorisi boş satırlar için yükleme ekranında varsayılan kategori seçebilirsiniz.',
        '4. Yeni kategori oluşturmak için adını yazın ve panelde ilgili seçeneği işaretleyin.',
        '5. G–J sütunlarına 1 veya 0 yazın. İngilizce ad, açıklamalar ve rozetler isteğe bağlıdır.',
        '6. Bu örnek sekme aktarılmaz. Aynı ürün listesi yeniden yüklenirse yeni ürün kayıtları açılır.',
        '7. Muhasebe stok kodu ve barkod bu şablonda kullanılmaz.',
    ):
        rehber.append([metin])

    liste = wb.create_sheet('Kategoriler')
    liste.append(['Aktif Menü Kategorileri'])
    liste.column_dimensions['A'].width = 36
    for kategori in kategoriler:
        liste.append([kategori.isim])
        liste.cell(liste.max_row, 1).data_type = 's'
    if kategoriler:
        from openpyxl.workbook.defined_name import DefinedName
        from openpyxl.worksheet.datavalidation import DataValidation

        wb.defined_names.add(DefinedName('MenuKategorileri', attr_text=f"'Kategoriler'!$A$2:$A${liste.max_row}"))
        kural = DataValidation(type='list', formula1='MenuKategorileri', allow_blank=True)
        ws.add_data_validation(kural)
        kural.add('A2:A1048576')

    for sheet in (ws, rehber):
        for index, width in enumerate((30, 30, 30, 14, 38, 38, 18, 14, 14, 14, 18), 1):
            header = sheet.cell(1, index)
            header.font = openpyxl.styles.Font(bold=True, color='FFFFFF')
            header.fill = openpyxl.styles.PatternFill('solid', fgColor='264653')
            sheet.column_dimensions[header.column_letter].width = width
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, download_name='urun_sablon.xlsx', as_attachment=True,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/r/<slug>/admin/excel_yukle', methods=['POST'])
@login_required
def t_excel_yukle(slug, tenant, me):
    f = request.files.get('excel_file')
    if not f or not f.filename.lower().endswith('.xlsx'):
        return jsonify(ok=False, mesaj='Geçerli bir .xlsx dosyası seçin.', hatalar=[])

    kategoriler = Kategori.query.filter_by(tenant_id=tenant.id).all()
    kategori_adlari = {}
    kategori_anahtarlari = {}
    for kategori in kategoriler:
        kategori_adlari.setdefault(kategori.isim, []).append(kategori)
        kategori_anahtarlari.setdefault(excel_kategori_anahtari(kategori.isim), []).append(kategori)

    varsayilan = None
    varsayilan_id = clean(request.form.get('varsayilan_kategori_id'))
    if varsayilan_id:
        secilen_id = parse_int(varsayilan_id, None)
        varsayilan = next((k for k in kategoriler if k.id == secilen_id and k.durum), None)
        if varsayilan is None:
            return jsonify(ok=False, mesaj='Varsayılan kategori aktif bir menü kategorisi olmalıdır.', hatalar=[])
    yeni_kategori_olustur = _as_bool(request.form.get('yeni_kategori_olustur'))

    try:
        wb = openpyxl.load_workbook(f, data_only=True, read_only=True)
    except Exception:
        return jsonify(ok=False, mesaj='Dosya okunamadı.', hatalar=[])

    eklenen, hatalar = 0, []
    try:
        ws = wb['Urunler'] if 'Urunler' in wb.sheetnames else wb.active
        for rn, row in enumerate(ws.iter_rows(min_row=2, max_col=len(EXCEL_URUN_SUTUNLARI), values_only=True), 2):
            if all(value is None or value == '' for value in row):
                continue
            kat_isim = str(row[0] or '').strip()
            isim = str(row[1] or '').strip()
            fiyat = parse_price(row[3])
            if not isim or len(isim) > 120:
                hatalar.append(f'Satır {rn}: Ürün adı boş veya 120 karakterden uzun.')
                continue
            if not kat_isim and varsayilan is None:
                hatalar.append(f'Satır {rn}: Bir kategori adı yazın veya panelden varsayılan kategori seçin.')
                continue
            if fiyat is None or fiyat < 0:
                hatalar.append(f'Satır {rn}: Satış fiyatı geçersiz.')
                continue

            kategori = varsayilan
            if kat_isim:
                anahtar = excel_kategori_anahtari(kat_isim)
                eslesenler = kategori_adlari.get(kat_isim) or kategori_anahtarlari.get(anahtar, [])
                if len(eslesenler) > 1:
                    hatalar.append(f'Satır {rn}: “{kat_isim}” birden fazla kategoriyle eşleşiyor. Tam kategori adını kullanın.')
                    continue
                if eslesenler:
                    kategori = eslesenler[0]
                    if not kategori.durum:
                        hatalar.append(f'Satır {rn}: “{kategori.isim}” kategorisi pasif.')
                        continue
                elif not yeni_kategori_olustur or len(kat_isim) > 80:
                    hatalar.append(f'Satır {rn}: “{kat_isim}” bulunamadı. Aktif bir kategori seçin veya yeni kategori oluşturmaya izin verin (en fazla 80 karakter).')
                    continue
                else:
                    kategori = Kategori(tenant_id=tenant.id, isim=kat_isim, durum=True)
                    db.session.add(kategori)
                    kategori_adlari[kat_isim] = [kategori]
                    kategori_anahtarlari[anahtar] = [kategori]

            db.session.add(Urun(
                tenant_id=tenant.id, kategori=kategori,
                isim=isim, isim_en=str(row[2] or isim).strip()[:120],
                fiyat=fiyat,
                aciklama=str(row[4] or '').strip(),
                aciklama_en=str(row[5] or '').strip(),
                resim='', durum=True,
                one_cikan=str(row[6] or '0').strip() == '1',
                badge_yeni=str(row[7] or '0').strip() == '1',
                badge_populer=str(row[8] or '0').strip() == '1',
                badge_acili=str(row[9] or '0').strip() == '1',
                aci_seviyesi=parse_int(row[10], 2, 0, 5),
            ))
            eklenen += 1

        if eklenen:
            stamp_price_update(tenant)
            db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception('Excel ürün aktarımı başarısız')
        return jsonify(ok=False, mesaj='Kayıt başarısız. Hiçbir ürün eklenmedi.', hatalar=hatalar[:10])
    finally:
        wb.close()

    if not eklenen:
        mesaj = 'Hiç ürün aktarılamadı.'
    elif hatalar:
        mesaj = f'{eklenen} ürün aktarıldı. {len(hatalar)} satır atlandı.'
    else:
        mesaj = f'{eklenen} ürün başarıyla aktarıldı!'
    return jsonify(ok=bool(eklenen), mesaj=mesaj, hatalar=hatalar[:10])


# ── Kullanıcılar ──
@app.route('/r/<slug>/admin/kullanici_ekle', methods=['POST'])
@login_required
def t_kullanici_ekle(slug, tenant, me):
    back = redirect(url_for('t_admin', slug=slug) + '#kullanicilar')
    if not me.is_superuser:
        err('Yetkisiz.'); return back
    uname = _fit(Kullanici, 'username', clean(request.form.get('username')))
    pw    = request.form.get('password', '')
    if not uname or not pw:
        err('Kullanıcı adı ve şifre zorunlu.'); return back
    if len(pw) < 6:
        err('Şifre en az 6 karakter olmalı.'); return back
    if Kullanici.query.filter_by(tenant_id=tenant.id, username=uname).first():
        err('Bu kullanıcı adı zaten var.'); return back
    try:
        u = Kullanici(tenant_id=tenant.id, username=uname,
                      is_superuser=bool(request.form.get('is_superuser')))
        u.set_password(pw); db.session.add(u); db.session.commit(); ok('Kullanıcı eklendi.')
    except Exception as e:
        db.session.rollback(); err(f'Kullanıcı eklenemedi: {e}')
    return back


@app.route('/r/<slug>/admin/kullanici_sil/<int:kid>')
@login_required
def t_kullanici_sil(slug, tenant, me, kid):
    if not me.is_superuser:
        err('Yetkisiz.'); return redirect(url_for('t_admin', slug=slug) + '#kullanicilar')
    u = Kullanici.query.filter_by(id=kid, tenant_id=tenant.id).first_or_404()
    if u.id == me.id:
        err('Kendinizi silemezsiniz.')
    else:
        db.session.delete(u); db.session.commit(); ok('Silindi.')
    return redirect(url_for('t_admin', slug=slug) + '#kullanicilar')


@app.route('/r/<slug>/admin/sifre/<int:kid>', methods=['POST'])
@login_required
def t_sifre(slug, tenant, me, kid):
    u = Kullanici.query.filter_by(id=kid, tenant_id=tenant.id).first_or_404()
    if not me.is_superuser and u.id != me.id:
        err('Yetkisiz.'); return redirect(url_for('t_admin', slug=slug) + '#kullanicilar')
    pw = request.form.get('new_password','')
    if not pw:
        err('Şifre boş olamaz.')
    elif len(pw) < 6:
        err('Şifre en az 6 karakter olmalı.')
    else:
        try:
            u.set_password(pw); db.session.commit(); ok('Şifre güncellendi.')
        except Exception as e:
            db.session.rollback(); err(f'Şifre güncellenemedi: {e}')
    return redirect(url_for('t_admin', slug=slug) + '#kullanicilar')


# ── QR Kodlar ──
def safe_color(v, default):
    v = (v or '').strip()
    if re.fullmatch(r'#[0-9a-fA-F]{6}', v):
        return v
    if re.fullmatch(r'#[0-9a-fA-F]{3}', v):
        return '#' + ''.join(c * 2 for c in v[1:])
    return default


def load_logo_source(tenant):
    """QR ortasındaki logo: URL ise indirir (BytesIO), yerel dosya adıysa yolunu döner. Yoksa None."""
    v = (tenant.logo or '').strip()
    if not v:
        return None
    if v.startswith(('http://', 'https://')):
        try:
            r = http_req.get(v, timeout=10)
            if r.status_code == 200 and 0 < len(r.content) < 8 * 1024 * 1024:
                return BytesIO(r.content)
        except Exception as e:
            print(f'QR logo indirilemedi: {e}')
        return None
    for sub in ('ayarlar', 'kategoriler'):
        for base in (app.config['UPLOAD_FOLDER'], '/tmp/uploads'):
            c = os.path.join(base, tenant.slug, sub, os.path.basename(v))
            if os.path.exists(c):
                return c
    return None


def qr_png_bytes(url, fg, bg, logo=None):
    buf = BytesIO()
    make_qr(url, safe_color(fg, '#000000'), safe_color(bg, '#ffffff'), logo).save(buf, format='PNG')
    buf.seek(0)
    return buf


def qr_svg_text(url, fg, bg):
    """Vektörel (SVG) QR. Logo içermez."""
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=1, border=3)
    qr.add_data(url)
    qr.make(fit=True)
    m = qr.get_matrix()
    n = len(m)
    parts = []
    for y, row in enumerate(m):
        x = 0
        while x < n:
            if row[x]:
                s = x
                while x < n and row[x]:
                    x += 1
                parts.append(f'M{s},{y}h{x - s}v1h-{x - s}z')
            else:
                x += 1
    fg, bg = safe_color(fg, '#000000'), safe_color(bg, '#ffffff')
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" width="1024" height="1024" '
            f'shape-rendering="crispEdges"><rect width="{n}" height="{n}" fill="{bg}"/>'
            f'<path d="{"".join(parts)}" fill="{fg}"/></svg>')


def _local_qr_file(slug, dosya):
    name = os.path.basename(dosya or '')
    if not name:
        return None
    for base in (app.config['UPLOAD_FOLDER'], '/tmp/uploads'):
        p = os.path.join(base, slug, 'qrcodes', name)
        if os.path.isfile(p):
            return p
    return None


def qr_response(q, tenant, attachment=False, fmt='png'):
    """QR'ı diske bağımlı olmadan üretip döner (Vercel'de de çalışır)."""
    base_name = secure_filename(q.isim) or f'qr_{q.id}'
    if fmt == 'svg':
        svg = qr_svg_text(q.hedef_url, q.renk_on, q.renk_arka)
        return send_file(BytesIO(svg.encode('utf-8')), mimetype='image/svg+xml',
                         as_attachment=attachment, download_name=f'{base_name}.svg', max_age=0)
    local = _local_qr_file(tenant.slug, q.dosya)
    if local:
        return send_file(local, mimetype='image/png', as_attachment=attachment,
                         download_name=f'{base_name}.png', max_age=0)
    logo = load_logo_source(tenant) if q.logo_var else None
    buf = qr_png_bytes(q.hedef_url, q.renk_on, q.renk_arka, logo)
    return send_file(buf, mimetype='image/png', as_attachment=attachment,
                     download_name=f'{base_name}.png', max_age=0)


@app.route('/r/<slug>/admin/qr_olustur', methods=['POST'])
@login_required
def t_qr_olustur(slug, tenant, me):
    back = redirect(url_for('t_admin', slug=slug) + '#qrcodes')
    isim = (clean(request.form.get('isim'), 'Menü QR'))[:100]
    url  = clean(request.form.get('hedef_url')) or default_menu_url(slug)
    if not re.match(r'^https?://', url, re.I):
        err('Hedef adres http:// veya https:// ile başlamalı.'); return back
    if len(url) > 255:
        err('Hedef adres çok uzun (en fazla 255 karakter).'); return back
    fg = safe_color(request.form.get('renk_on'),   '#000000')
    bg = safe_color(request.form.get('renk_arka'), '#ffffff')
    if fg.lower() == bg.lower():
        err('QR rengi ile arka plan rengi aynı olamaz.'); return back

    logo, logo_var = None, False
    if request.form.get('logo_ekle'):
        logo = load_logo_source(tenant)
        logo_var = logo is not None
        if not logo_var:
            flash('Logo yüklenemedi veya tanımlı değil; QR logosuz oluşturuldu.', 'warning')
    try:
        qr_png_bytes(url, fg, bg, logo)          # üretilebildiğini kaydetmeden önce doğrula
        db.session.add(QRCodeItem(
            tenant_id=tenant.id, isim=isim, hedef_url=url, dosya=f'{uuid.uuid4().hex}.png',
            kilitli=True, silme_hazir=False, renk_on=fg, renk_arka=bg, logo_var=logo_var))
        db.session.commit()
        ok('QR oluşturuldu.')
    except Exception as e:
        db.session.rollback()
        print(f'QR oluşturma hatası: {e}')
        err(f'QR oluşturulamadı: {e}')
    return back


@app.route('/r/<slug>/admin/qr_gorsel/<int:qid>')
@login_required
def t_qr_gorsel(slug, tenant, me, qid):
    q = QRCodeItem.query.filter_by(id=qid, tenant_id=tenant.id).first_or_404()
    return qr_response(q, tenant)


@app.route('/r/<slug>/admin/qr_indir/<int:qid>')
@login_required
def t_qr_indir(slug, tenant, me, qid):
    q = QRCodeItem.query.filter_by(id=qid, tenant_id=tenant.id).first_or_404()
    fmt = 'svg' if request.args.get('fmt') == 'svg' else 'png'
    return qr_response(q, tenant, attachment=True, fmt=fmt)


@app.route('/static/uploads/<slug>/qrcodes/<path:dosya>')
def qr_static_uyum(slug, dosya):
    """Eski şablonlar QR resmini /static/uploads/<slug>/qrcodes/<dosya> adresinden ister.
    Vercel'de bu dosyalar yok; QR'ı kayıtlı verisinden üretip döneriz (şablon değiştirmeden çalışır)."""
    tenant = Tenant.query.filter_by(slug=slug, aktif=True).first_or_404()
    q = QRCodeItem.query.filter_by(tenant_id=tenant.id, dosya=os.path.basename(dosya)).first_or_404()
    return qr_response(q, tenant, attachment=bool(request.args.get('indir')))


@app.route('/r/<slug>/qr.png')
def menu_qr_public(slug):
    """Menünün kendi QR'ı (giriş gerekmez). Taratınca canlı menü açılır."""
    tenant = Tenant.query.filter_by(slug=slug, aktif=True).first_or_404()
    buf = qr_png_bytes(default_menu_url(slug), '#000000', '#ffffff', None)
    return send_file(buf, mimetype='image/png', as_attachment=bool(request.args.get('indir')),
                     download_name=f'{slug}_menu_qr.png', max_age=0)


@app.route('/r/<slug>/admin/qr_kilit/<int:qid>')
@login_required
def t_qr_kilit(slug, tenant, me, qid):
    q = QRCodeItem.query.filter_by(id=qid, tenant_id=tenant.id).first_or_404()
    q.kilitli = not q.kilitli
    if q.kilitli: q.silme_hazir = False
    db.session.commit(); ok('Kilit güncellendi.')
    return redirect(url_for('t_admin', slug=slug) + '#qrcodes')


@app.route('/r/<slug>/admin/qr_hazirla/<int:qid>')
@login_required
def t_qr_hazirla(slug, tenant, me, qid):
    q = QRCodeItem.query.filter_by(id=qid, tenant_id=tenant.id).first_or_404()
    if q.kilitli: err('Önce kilidi aç.')
    else: q.silme_hazir = True; db.session.commit(); ok('Adım 1 aktif.')
    return redirect(url_for('t_admin', slug=slug) + '#qrcodes')


@app.route('/r/<slug>/admin/qr_iptal/<int:qid>')
@login_required
def t_qr_iptal(slug, tenant, me, qid):
    q = QRCodeItem.query.filter_by(id=qid, tenant_id=tenant.id).first_or_404()
    q.silme_hazir = False; db.session.commit(); ok('İptal edildi.')
    return redirect(url_for('t_admin', slug=slug) + '#qrcodes')


@app.route('/r/<slug>/admin/qr_sil/<int:qid>')
@login_required
def t_qr_sil(slug, tenant, me, qid):
    q = QRCodeItem.query.filter_by(id=qid, tenant_id=tenant.id).first_or_404()
    if not q.kilitli and q.silme_hazir:
        try:
            fp = _local_qr_file(slug, q.dosya)
            db.session.delete(q); db.session.commit()
            if fp:
                try: os.remove(fp)
                except OSError: pass
            ok('QR silindi.')
        except Exception as e:
            db.session.rollback(); err(f'QR silinemedi: {e}')
    else:
        err('Silme koşulları sağlanmadı.')
    return redirect(url_for('t_admin', slug=slug) + '#qrcodes')


def remap_menu_url(url, old_slug, new_slug, new_base=''):
    """Yedek başka bir restorana/alan adına yüklenirken menü bağlantılarını yeni hedefe çevirir.
    Böylece QR yanlışlıkla başka restoranın menüsüne gitmez."""
    p = urlparse(url)
    path, scheme, netloc = p.path, p.scheme, p.netloc
    if old_slug and new_slug and old_slug != new_slug:
        path = re.sub(rf'^/r/{re.escape(old_slug)}(?=/|$)', f'/r/{new_slug}', path)
    if new_base and path.startswith('/r/'):
        nb = urlparse(new_base)
        if nb.scheme and nb.netloc:
            scheme, netloc = nb.scheme, nb.netloc
    return urlunparse((scheme, netloc, path, p.params, p.query, p.fragment))


def _open_backup_zip(stream):
    """Zip'i güvenle açar: dosya sayısı/boyut sınırı, yol güvenliği."""
    zf = zipfile.ZipFile(stream)
    infos = zf.infolist()
    if len(infos) > 5000:
        raise ValueError('Yedekte çok fazla dosya var.')
    if sum(i.file_size for i in infos) > 150 * 1024 * 1024:
        raise ValueError('Yedek çok büyük (açılmış boyut 150 MB üstü).')
    for i in infos:
        n = i.filename
        if n.startswith('/') or '\\' in n or '..' in n.split('/'):
            raise ValueError(f'Güvensiz dosya yolu: {n}')
    return zf


@app.route('/r/<slug>/admin/qr_yedek')
@login_required
def t_qr_yedek(slug, tenant, me):
    qrs = QRCodeItem.query.filter_by(tenant_id=tenant.id).order_by(QRCodeItem.id.asc()).all()
    payload = {
        'version': 1,
        'type': 'qr_backup',
        'tenant_slug': tenant.slug,
        'tenant_name': tenant.restoran_adi,
        'exported_at': datetime.utcnow().isoformat() + 'Z',
        'qrcodes': [
            {'id': q.id, 'isim': q.isim, 'hedef_url': q.hedef_url, 'dosya': q.dosya,
             'kilitli': q.kilitli, 'silme_hazir': q.silme_hazir, 'renk_on': q.renk_on,
             'renk_arka': q.renk_arka, 'logo_var': q.logo_var}
            for q in qrs
        ],
    }
    try:
        logo = load_logo_source(tenant) if any(q.logo_var for q in qrs) else None
        logo_bytes = logo.getvalue() if isinstance(logo, BytesIO) else None
        buf = BytesIO()
        with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr('qr_backup.json', json.dumps(payload, ensure_ascii=False, indent=2))
            for q in qrs:
                local = _local_qr_file(slug, q.dosya)
                if local:
                    z.write(local, arcname=f'qrcodes/{q.dosya}')
                else:
                    lg = BytesIO(logo_bytes) if (q.logo_var and logo_bytes) else (logo if q.logo_var else None)
                    z.writestr(f'qrcodes/{q.dosya}', qr_png_bytes(q.hedef_url, q.renk_on, q.renk_arka, lg).getvalue())
        buf.seek(0)
        fname = f'qr_yedek_{slug}_{datetime.utcnow().strftime("%Y%m%d_%H%M%S")}.zip'
        return send_file(buf, as_attachment=True, download_name=fname, mimetype='application/zip')
    except Exception as e:
        print(f'QR yedek hatası: {e}')
        err(f'QR yedeği oluşturulamadı: {e}')
        return redirect(url_for('t_admin', slug=slug) + '#qrcodes')


@app.route('/r/<slug>/admin/qr_yukle', methods=['POST'])
@login_required
def t_qr_yukle(slug, tenant, me):
    back = redirect(url_for('t_admin', slug=slug) + '#qrcodes')
    file = request.files.get('backup_file')
    if not file or not file.filename.lower().endswith('.zip'):
        err('Geçerli bir QR yedeği (.zip) seç.'); return back

    # Güvenli varsayılan: merge. 'replace' ancak açıkça seçilirse.
    restore_mode = 'replace' if request.form.get('restore_mode') == 'replace' else 'merge'
    try:
        zf = _open_backup_zip(file.stream)
        names = set(zf.namelist())
        if 'qr_backup.json' not in names:
            raise ValueError('qr_backup.json bulunamadı.')
        payload = json.loads(zf.read('qr_backup.json').decode('utf-8'))
        if payload.get('type') != 'qr_backup':
            raise ValueError('Yedek türü QR değil.')
    except Exception as e:
        err(f'Yedek okunamadı: {e}'); return back

    old_slug = payload.get('tenant_slug') or ''
    items = payload.get('qrcodes') or []
    if restore_mode == 'replace' and not items:
        err('Yedekte QR yok; mevcut QR kodlar silinmedi.'); return back

    try:
        existing = QRCodeItem.query.filter_by(tenant_id=tenant.id).all()
        if restore_mode == 'replace':
            for old in existing:
                db.session.delete(old)
            db.session.flush()
            existing = []
        seen = {(q.isim, q.hedef_url) for q in existing}
        used_names = {q.dosya for q in existing}
        imported = skipped = 0
        for item in items:
            url = remap_menu_url(str(item.get('hedef_url') or ''), old_slug, slug)
            if not re.match(r'^https?://', url, re.I) or len(url) > 255:
                skipped += 1; continue
            isim = str(item.get('isim') or 'QR')[:100]
            if (isim, url) in seen:
                skipped += 1; continue
            dosya = secure_filename(item.get('dosya') or '') or f'{uuid.uuid4().hex}.png'
            if dosya in used_names:
                dosya = f'{uuid.uuid4().hex}.png'
            used_names.add(dosya); seen.add((isim, url))
            arc = f'qrcodes/{item.get("dosya")}'
            if arc in names and not IS_VERCEL:       # varsa PNG'yi de geri koy (yerelde)
                try:
                    with open(os.path.join(upload_dir(slug, 'qrcodes'), dosya), 'wb') as out:
                        out.write(zf.read(arc))
                except OSError:
                    pass
            db.session.add(QRCodeItem(
                tenant_id=tenant.id, isim=isim, hedef_url=url, dosya=dosya,
                kilitli=_as_bool(item.get('kilitli'), True),
                silme_hazir=_as_bool(item.get('silme_hazir'), False),
                renk_on=safe_color(item.get('renk_on'), '#000000'),
                renk_arka=safe_color(item.get('renk_arka'), '#ffffff'),
                logo_var=_as_bool(item.get('logo_var'), False)))
            imported += 1
        db.session.commit()      # silme + ekleme tek işlemde: hata olursa hiçbir şey değişmez
        ok(f'{imported} QR kod içe aktarıldı. {skipped} öğe atlandı.')
    except Exception as e:
        db.session.rollback()
        print(f'QR geri yükleme hatası: {e}')
        err(f'QR geri yükleme başarısız, mevcut veriler korundu: {e}')
    return back


@app.route('/superadmin/sifre/<int:tid>', methods=['POST'])
@sa_required
def sa_sifre(tid):
    t = Tenant.query.get_or_404(tid)
    pw = request.form.get('new_password', '').strip()
    if not pw:
        err('Şifre boş olamaz.')
        return redirect(url_for('sa_panel'))
    u = Kullanici.query.filter_by(tenant_id=t.id, is_superuser=True).first()
    if not u:
        err('Admin kullanıcı bulunamadı.')
        return redirect(url_for('sa_panel'))
    u.set_password(pw)
    db.session.commit()
    ok(f'"{t.restoran_adi}" admin şifresi güncellendi.')
    return redirect(url_for('sa_panel'))


# ══════════════════════════════════════════════
#  MÜŞTERİ YÖNETİMİ
# ══════════════════════════════════════════════


@app.route('/superadmin/musteri_ekle', methods=['POST'])
@sa_required
def sa_musteri_ekle():
    ad = (request.form.get('ad_soyad') or '').strip()
    if not ad:
        err('Ad Soyad zorunludur.'); return redirect(url_for('sa_panel'))
    kod = musteri_kodu_uret()
    m = Musteri(
        musteri_kodu = kod,
        ad_soyad     = ad,
        telefon      = (request.form.get('telefon') or '').strip(),
        email        = (request.form.get('email') or '').strip(),
        tc_vkn       = (request.form.get('tc_vkn') or '').strip(),
        sehir        = (request.form.get('sehir') or '').strip(),
        ilce         = (request.form.get('ilce') or '').strip(),
        notlar       = (request.form.get('notlar') or '').strip(),
    )
    db.session.add(m)
    db.session.commit()
    m.referans_kodu = referans_kodu_uret(m.id)
    db.session.commit()
    ok(f'Müşteri "{ad}" oluşturuldu. Kod: {kod}')
    return redirect(url_for('sa_panel'))


@app.route('/superadmin/musteri_duzenle/<int:mid>', methods=['POST'])
@sa_required
def sa_musteri_duzenle(mid):
    m = Musteri.query.get_or_404(mid)
    m.ad_soyad = (request.form.get('ad_soyad') or m.ad_soyad).strip()
    m.telefon  = (request.form.get('telefon') or '').strip()
    m.email    = (request.form.get('email') or '').strip()
    m.tc_vkn   = (request.form.get('tc_vkn') or '').strip()
    m.sehir    = (request.form.get('sehir') or '').strip()
    m.ilce     = (request.form.get('ilce') or '').strip()
    m.notlar   = (request.form.get('notlar') or '').strip()
    db.session.commit()
    ok('Müşteri güncellendi.')
    return redirect(url_for('sa_panel'))


@app.route('/superadmin/musteri_sil/<int:mid>', methods=['POST'])
@sa_required
def sa_musteri_sil(mid):
    m = Musteri.query.get_or_404(mid)
    for t in m.restoranlar:
        t.musteri_id = None
    db.session.delete(m)
    db.session.commit()
    ok('Müşteri silindi.')
    return redirect(url_for('sa_panel'))


@app.route('/superadmin/lisans_ata/<int:mid>', methods=['POST'])
@sa_required
def sa_lisans_ata(mid):
    m    = Musteri.query.get_or_404(mid)
    slug = (request.form.get('slug') or '').lower().strip().replace(' ', '-')
    isim = (request.form.get('restoran_adi') or m.ad_soyad).strip()
    pw   = request.form.get('password', 'admin123')
    paket = request.form.get('paket', 'temel')
    sure  = int(request.form.get('sure', 12) or 12)
    ucret = float(request.form.get('ucret', 0) or 0)
    odeme = request.form.get('odeme_tipi', 'nakit')
    odendi = bool(request.form.get('odendi_mi'))
    referans_kodu = clean(request.form.get('referans_kodu')).upper()

    if not slug:
        err('Slug zorunludur.'); return redirect(url_for('sa_panel'))
    if Tenant.query.filter_by(slug=slug).first():
        err(f'"{slug}" zaten kullanımda.'); return redirect(url_for('sa_panel'))

    bas   = datetime.now()
    bitis = bas + timedelta(days=14) if paket == 'deneme' else bas + timedelta(days=30 * sure)
    kod   = restoran_kodu_uret()
    referrer = Musteri.query.filter_by(referans_kodu=referans_kodu).first() if referans_kodu else None

    t = Tenant(
        slug=slug, restoran_adi=isim, paket=paket,
        aktif=True, musteri_id=m.id,
        restoran_kodu=kod,
        lisans_bitis=bitis,
        lisans_tipi=request.form.get('lisans_tipi', 'yillik'),
        ucret=0 if paket == 'deneme' else ucret,
        odeme_tipi=odeme,
        odendi_mi=odendi if paket != 'deneme' else False,
        sozlesme_tarihi=bas,
        referrer_id=referrer.id if referrer and referrer.id != m.id else None,
    )
    db.session.add(t); db.session.flush()

    u = Kullanici(tenant_id=t.id, username='admin', is_superuser=True)
    u.set_password(pw)
    db.session.add(u)
    db.session.commit()

    for sub in ['kategoriler', 'urunler', 'qrcodes', 'ayarlar']:
        upload_dir(slug, sub)

    sure_mesaji = '14 günlük deneme' if paket == 'deneme' else f'{sure} ay lisans'
    ok(f'Restoran "{isim}" oluşturuldu. Kod: {kod} | {sure_mesaji} | /r/{slug}/')
    return redirect(url_for('sa_panel'))


@app.route('/superadmin/lisans_yenile/<int:tid>', methods=['POST'])
@sa_required
def sa_lisans_yenile(tid):
    t    = Tenant.query.get_or_404(tid)
    sure = int(request.form.get('sure', 12) or 12)
    bas  = t.lisans_bitis if t.lisans_bitis and t.lisans_bitis > datetime.now() else datetime.now()
    t.lisans_bitis = bas + timedelta(days=30 * sure)
    t.aktif = True
    db.session.commit()
    ok(f'{t.restoran_adi} lisansı {sure} ay uzatıldı.')
    return redirect(url_for('sa_panel'))


@app.route('/superadmin/musteri_export')
@sa_required
def sa_musteri_export():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Musteriler'
    ws.append([
        'Musteri Kodu', 'Referans Kodu', 'Ad Soyad', 'Telefon', 'E-posta',
        'Sehir', 'Ilce', 'Restoran Sayisi', 'Toplam Gelir', 'Son Iletisim'
    ])

    musteriler = Musteri.query.order_by(Musteri.created_at.desc(), Musteri.id.desc()).all()
    for musteri in musteriler:
        restoranlar = Tenant.query.filter_by(musteri_id=musteri.id).all()
        son_iletisimler = [t.son_iletisim for t in restoranlar if t.son_iletisim]
        son_iletisim = max(son_iletisimler).strftime('%d.%m.%Y %H:%M') if son_iletisimler else ''
        ws.append([
            musteri.musteri_kodu,
            musteri.referans_kodu or referans_kodu_uret(musteri.id),
            musteri.ad_soyad,
            musteri.telefon,
            musteri.email,
            musteri.sehir,
            musteri.ilce,
            len(restoranlar),
            round(sum(t.ucret or 0 for t in restoranlar), 2),
            son_iletisim,
        ])

    for col in ws.columns:
        width = max(len(str(cell.value or '')) for cell in col[:20]) + 4
        ws.column_dimensions[col[0].column_letter].width = min(max(width, 14), 28)

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        download_name=f'musteriler_{datetime.now().strftime("%Y%m%d_%H%M")}.xlsx',
        as_attachment=True,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


@app.route('/superadmin/referans_export')
@sa_required
def sa_referans_export():
    """Referans sistemi Excel export"""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Referanslar'
    ws.append(['Musteri Kodu', 'Ad Soyad', 'Referans Kodu', 'Yonlendirme Sayisi', 'Gelir (TL)'])
    musteriler = Musteri.query.order_by(Musteri.id).all()
    for m in musteriler:
        referred = Tenant.query.filter_by(referrer_id=m.id).all()
        gelir = sum(t.ucret or 0 for t in referred)
        ws.append([
            m.musteri_kodu,
            m.ad_soyad,
            m.referans_kodu or '',
            len(referred),
            round(gelir, 2),
        ])
    buf = BytesIO()
    wb.save(buf); buf.seek(0)
    return send_file(buf,
        download_name=f'referanslar_{datetime.now().strftime("%Y%m%d_%H%M")}.xlsx',
        as_attachment=True,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


@app.route('/superadmin/iletisim/<int:tid>', methods=['POST'])
@sa_required
def sa_iletisim(tid):
    from datetime import datetime
    t = Tenant.query.get_or_404(tid)
    t.iletisim_notu = (request.form.get('iletisim_notu') or '').strip()
    t.son_iletisim  = datetime.now()
    db.session.commit()
    ok('İletişim notu güncellendi.')
    return redirect(url_for('sa_panel'))



# ── Resim Kaldır ──
@app.route('/r/<slug>/admin/kat_resim_sil/<int:kid>/<tip>')
@login_required
def t_kat_resim_sil(slug, tenant, me, kid, tip):
    k = Kategori.query.filter_by(id=kid, tenant_id=tenant.id).first_or_404()
    if tip not in ('resim', 'banner'):
        return jsonify({'ok': False, 'error': 'Geçersiz tip'}), 400
    eski = getattr(k, tip)
    setattr(k, tip, '')
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 500
    delete_stored_image(eski, slug, 'kategoriler')
    return jsonify({'ok': True})


@app.route('/r/<slug>/admin/urun_resim_sil/<int:uid>')
@login_required
def t_urun_resim_sil(slug, tenant, me, uid):
    u = Urun.query.filter_by(id=uid, tenant_id=tenant.id).first_or_404()
    eski = u.resim
    u.resim = ''
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 500
    delete_stored_image(eski, slug, 'urunler')
    return jsonify({'ok': True})


# ── Sıralama ──
@app.route('/r/<slug>/admin/kat_sirala', methods=['POST'])
@login_required
def t_kat_sirala(slug, tenant, me):
    ids = [parse_int(x, None) for x in ((request.get_json(silent=True) or {}).get('ids') or [])]
    try:
        for i, kid in enumerate(x for x in ids if x is not None):
            k = Kategori.query.filter_by(id=kid, tenant_id=tenant.id).first()
            if k: k.sira = i
        db.session.commit()
        return jsonify({'ok': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'ok': False, 'mesaj': f'Sıralama kaydedilemedi: {e}'}), 500


@app.route('/r/<slug>/admin/urun_sirala', methods=['POST'])
@login_required
def t_urun_sirala(slug, tenant, me):
    ids = [parse_int(x, None) for x in ((request.get_json(silent=True) or {}).get('ids') or [])]
    try:
        for i, uid in enumerate(x for x in ids if x is not None):
            u = Urun.query.filter_by(id=uid, tenant_id=tenant.id).first()
            if u: u.sira = i
        db.session.commit()
        return jsonify({'ok': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'ok': False, 'mesaj': f'Sıralama kaydedilemedi: {e}'}), 500


@app.route('/r/<slug>/admin/hizli_fiyat/<int:uid>', methods=['POST'])
@login_required
def t_hizli_fiyat(slug, tenant, me, uid):
    from flask import jsonify
    u = Urun.query.filter_by(id=uid, tenant_id=tenant.id).first_or_404()
    fiyat = parse_price(request.form.get('fiyat'))
    if fiyat is None or fiyat < 0:
        return jsonify({'ok': False, 'mesaj': 'Geçersiz fiyat.'})
    u.fiyat = fiyat
    stamp_price_update(tenant)
    db.session.commit()
    return jsonify({'ok': True, 'fiyat': fiyat})


@app.route('/r/<slug>/admin/fiyat_pdf')
@login_required
def t_fiyat_pdf(slug, tenant, me):
    """Yasal fiyat listesi PDF'i (Fiyat Etiketi Yönetmeliği'ne uygun)"""
    from io import BytesIO
    from datetime import datetime
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas
        from reportlab.lib.units import cm
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
    except ImportError:
        return 'PDF kütüphanesi eksik. Terminalde çalıştırın: pip install reportlab', 500

    # Türkçe karakter desteği için font
    import os as _os
    font_name = 'Helvetica'
    font_bold = 'Helvetica-Bold'
    font_pairs = [
        (_os.path.join(app.root_path, 'fonts', 'DejaVuSans.ttf'), _os.path.join(app.root_path, 'fonts', 'DejaVuSans-Bold.ttf')),
        ('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'),
        ('/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf', '/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf'),
        ('C:/Windows/Fonts/arial.ttf', 'C:/Windows/Fonts/arialbd.ttf'),
        ('/Library/Fonts/Arial.ttf', '/Library/Fonts/Arial Bold.ttf'),
    ]
    for reg_path, bold_path in font_pairs:
        if _os.path.exists(reg_path):
            try:
                pdfmetrics.registerFont(TTFont('TR', reg_path))
                font_name = font_bold = 'TR'
                if _os.path.exists(bold_path):
                    pdfmetrics.registerFont(TTFont('TR-Bold', bold_path))
                    font_bold = 'TR-Bold'
                break
            except Exception as e:
                print(f'PDF font yüklenemedi ({reg_path}): {e}')

    # Türkçe font bulunamazsa (Vercel'de olabilir) harfleri ASCII'ye çevir: kutucuk/bozuk karakter çıkmasın
    _TR_MAP = str.maketrans('çğıöşüÇĞİÖŞÜ', 'cgiosuCGIOSU')
    def T(x):
        x = str(x or '')
        return x if font_name != 'Helvetica' else x.translate(_TR_MAP)
    def TUP(x):
        return T(str(x or '').replace('i', 'İ').replace('ı', 'I').upper())

    buffer = BytesIO()
    p = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4
    margin = 2 * cm

    # Başlık
    y = height - margin
    p.setFont(font_bold, 18)
    p.drawCentredString(width/2, y, T(tenant.restoran_adi or 'Restoran'))
    y -= 0.7 * cm
    p.setFont(font_name, 10)
    p.setFillColorRGB(0.4, 0.4, 0.4)
    p.drawCentredString(width/2, y, 'FIYAT LISTESI')
    y -= 0.5 * cm
    p.setFont(font_name, 8)
    p.drawCentredString(width/2, y, f'Guncel Tarih: {datetime.now().strftime("%d.%m.%Y %H:%M")}')
    y -= 0.4 * cm

    # Yasal not
    p.setFont(font_name, 7)
    p.setFillColorRGB(0.6, 0.6, 0.6)
    p.drawCentredString(width/2, y, 'Fiyat Etiketi Yonetmeligi (R.G. 11.10.2025/33044) kapsaminda hazirlanmistir.')
    y -= 0.8 * cm

    # Çizgi
    p.setStrokeColorRGB(0.85, 0.85, 0.85)
    p.line(margin, y, width - margin, y)
    y -= 0.7 * cm

    # Kategoriler
    p.setFillColorRGB(0, 0, 0)
    kategoriler = Kategori.query.filter_by(tenant_id=tenant.id, durum=True).order_by(Kategori.sira, Kategori.id.desc()).all()

    for kat in kategoriler:
        urunler = [u for u in kat.urunler if u.durum]
        if not urunler:
            continue

        # Yeni sayfa kontrol
        if y < margin + 4*cm:
            p.showPage()
            y = height - margin

        # Kategori başlığı
        p.setFillColorRGB(0.95, 0.61, 0.07)
        p.rect(margin, y - 0.3*cm, width - 2*margin, 0.7*cm, fill=1, stroke=0)
        p.setFillColorRGB(1, 1, 1)
        p.setFont(font_bold, 11)
        p.drawString(margin + 0.3*cm, y - 0.05*cm, TUP(kat.isim))
        y -= 1.2 * cm

        # Ürünler
        p.setFillColorRGB(0, 0, 0)
        for u in urunler:
            if y < margin + 1*cm:
                p.showPage()
                y = height - margin

            p.setFont(font_bold, 10)
            p.drawString(margin + 0.3*cm, y, T(u.isim))
            p.setFont(font_bold, 10)
            fiyat_str = format_try(u.fiyat) + ' TL'
            p.drawRightString(width - margin - 0.3*cm, y, fiyat_str)

            if u.aciklama:
                y -= 0.45 * cm
                p.setFont(font_name, 8)
                p.setFillColorRGB(0.5, 0.5, 0.5)
                aciklama = u.aciklama[:120] + ('...' if len(u.aciklama) > 120 else '')
                p.drawString(margin + 0.3*cm, y, T(aciklama))
                p.setFillColorRGB(0, 0, 0)

            y -= 0.55 * cm

        y -= 0.4 * cm

    # Alt bilgi - sayfa sonuna
    p.setFont(font_name, 8)
    p.setFillColorRGB(0.5, 0.5, 0.5)
    if tenant.kdv_dahil:
        p.drawCentredString(width/2, margin/2, '* Fiyatlara KDV dahildir.')

    p.save()
    buffer.seek(0)

    from flask import send_file
    return send_file(
        buffer,
        as_attachment=True,
        download_name=f'{slug}_fiyat_listesi_{datetime.now().strftime("%Y%m%d")}.pdf',
        mimetype='application/pdf'
    )


# ═══════════════════════════════════════════════════════════════
#  TAM QR MENÜ YEDEKLEME / GERİ YÜKLEME
#  Kapsam: restoran ayarları, kategoriler, ürünler (kalori/alerjen dahil), QR kodlar, görseller.
#  Kapsam DIŞI (bilinçli): kullanıcı/şifreler, sipariş, yazıcı, builder, müşteri/tahsilat, lisans/ödeme.
#
#  TAŞIMA NOTLARI (başka sunucu/ortam):
#   1) Yeni ortamda önce şemayı kur:  flask --app app init-db   (DATABASE_URL yeni veritabanını göstermeli)
#   2) Restoranı süper admin panelinden oluştur (aynı veya yeni slug).
#   3) Yeni ortamda SUPABASE_* (veya R2_*) env değişkenlerini tanımla; bucket Public olmalı.
#   4) Yedeği 'gorseller=1' (görselleri pakete dahil et) ile indirirsen görseller yeni depoya yeniden yüklenir;
#      indirmezsen yedek yalnızca URL'leri saklar -> ESKİ depo/bucket silinmemeli.
#   5) Yeni alan adı kullanıyorsan geri yüklerken "Yeni alan adı" kutusunu doldur (QR bağlantıları güncellenir).
#   6) Kullanıcılar yedeğe girmez: yeni ortamda restoran yöneticisini ayrıca oluştur.
#   7) Vercel istek gövdesi sınırı ~4,5 MB: büyük yedekleri yerelde veya kendi sunucunda geri yükle.
# ═══════════════════════════════════════════════════════════════
BACKUP_VERSION = 2
BACKUP_TENANT_FIELDS = ['restoran_adi', 'restoran_adi_en', 'whatsapp', 'instagram', 'konum_url',
                        'wifi_sifresi', 'splash_text', 'tema', 'menu_gorunum', 'menu_modu', 'white_mod',
                        'aktif_diller', 'kdv_dahil', 'acilis_saati', 'kapanis_saati',
                        'service_fee_percentage']
BACKUP_KAT_FIELDS = ['isim', 'isim_en', 'aciklama', 'aciklama_en', 'ikon', 'durum', 'sira']
BACKUP_URUN_FIELDS = ['isim', 'isim_en', 'isim_ru', 'isim_it', 'isim_de', 'isim_fr', 'fiyat',
                      'aciklama', 'aciklama_en', 'aciklama_ru', 'aciklama_it', 'aciklama_de', 'aciklama_fr',
                      'durum', 'one_cikan', 'badge_yeni', 'badge_populer', 'badge_acili', 'aci_seviyesi',
                      'alerjen_notu', 'alerjen_notu_en', 'kalori', 'servis_suresi_dk', 'calorie',
                      'portion_weight', 'meat_origin', 'allergens', 'contains_alcohol', 'sira', 'urun_tipi']


def storage_mode():
    if SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY: return 'supabase'
    if R2_ACCESS_KEY and R2_SECRET_KEY and R2_ENDPOINT: return 'r2'
    return 'vercel-tmp' if IS_VERCEL else 'local'


def _sha256(b):
    return hashlib.sha256(b).hexdigest()


def build_menu_backup(tenant, include_remote=False):
    """Restoranın tüm QR menü verisini zip (BytesIO) olarak üretir."""
    slug = tenant.slug
    budget = {'left': 3_500_000 if IS_VERCEL else 200_000_000}
    files, notes, cache = {}, [], {}

    def add_file(raw, name_hint, url=None):
        base = secure_filename(name_hint) or 'gorsel'
        arc = f'images/{len(files) + 1:04d}_{base}'
        files[arc] = raw
        budget['left'] -= len(raw)
        return {'kind': 'file', 'path': arc, 'url': url, 'sha256': _sha256(raw), 'size': len(raw)}

    def img(value, sub):
        v = (value or '').strip()
        if not v:
            return None
        if v in cache:
            return cache[v]
        ref = None
        if v.startswith(('http://', 'https://')):
            ref = {'kind': 'url', 'url': v}
            if include_remote:
                try:
                    r = http_req.get(v, timeout=15)
                    if r.status_code == 200 and r.content and len(r.content) <= budget['left']:
                        ref = add_file(r.content, os.path.basename(urlparse(v).path), v)
                    else:
                        notes.append(f'Pakete eklenemedi (boyut sınırı veya erişim): {v}')
                except Exception as e:
                    notes.append(f'İndirilemedi ({e}): {v}')
        else:
            ref = {'kind': 'missing', 'value': v}
            for base in (app.config['UPLOAD_FOLDER'], '/tmp/uploads'):
                p = os.path.join(base, slug, sub, os.path.basename(v))
                if os.path.isfile(p):
                    with open(p, 'rb') as fh:
                        raw = fh.read()
                    if len(raw) <= budget['left']:
                        ref = add_file(raw, os.path.basename(v))
                    break
            if ref['kind'] == 'missing':
                notes.append(f'Yerel görsel bulunamadı: {sub}/{v}')
        cache[v] = ref
        return ref

    kats = Kategori.query.filter_by(tenant_id=tenant.id).order_by(Kategori.sira, Kategori.id).all()
    urunler = Urun.query.filter_by(tenant_id=tenant.id).order_by(Urun.kategori_id, Urun.sira, Urun.id).all()
    qrs = QRCodeItem.query.filter_by(tenant_id=tenant.id).order_by(QRCodeItem.id).all()

    data = {
        'tenant': {**{f: getattr(tenant, f) for f in BACKUP_TENANT_FIELDS},
                   'slug': slug,
                   'logo': img(tenant.logo, 'ayarlar'), 'banner': img(tenant.banner, 'ayarlar')},
        'kategoriler': [{'ref': k.id, **{f: getattr(k, f) for f in BACKUP_KAT_FIELDS},
                         'resim': img(k.resim, 'kategoriler'), 'banner': img(k.banner, 'kategoriler')}
                        for k in kats],
        'urunler': [{'ref': u.id, 'kategori_ref': u.kategori_id,
                     **{f: getattr(u, f) for f in BACKUP_URUN_FIELDS},
                     'resim': img(u.resim, 'urunler')} for u in urunler],
        'qrcodes': [{'isim': q.isim, 'hedef_url': q.hedef_url, 'kilitli': q.kilitli,
                     'renk_on': q.renk_on, 'renk_arka': q.renk_arka, 'logo_var': q.logo_var}
                    for q in qrs],
    }
    data_raw = json.dumps(data, ensure_ascii=False, indent=1, default=str).encode('utf-8')

    # Okunabilir QR PNG'leri (bilgi amaçlı; geri yükleme bunlara ihtiyaç duymaz)
    qr_pngs = {}
    try:
        logo = load_logo_source(tenant) if any(q.logo_var for q in qrs) else None
        logo_bytes = logo.getvalue() if isinstance(logo, BytesIO) else None
        for q in qrs:
            if budget['left'] < 200_000: break
            lg = BytesIO(logo_bytes) if (q.logo_var and logo_bytes) else (logo if (q.logo_var and isinstance(logo, str)) else None)
            raw = qr_png_bytes(q.hedef_url, q.renk_on, q.renk_arka, lg).getvalue()
            qr_pngs[f'qrcodes/{q.id}_{secure_filename(q.isim) or "qr"}.png'] = raw
            budget['left'] -= len(raw)
    except Exception as e:
        notes.append(f'QR PNG önizlemeleri eklenemedi: {e}')

    manifest = {
        'type': 'menu_full_backup', 'version': BACKUP_VERSION, 'app': 'qrmenu',
        'exported_at': datetime.utcnow().isoformat() + 'Z',
        'tenant_slug': slug, 'tenant_name': tenant.restoran_adi,
        'storage_mode': storage_mode(), 'includes_remote_images': bool(include_remote),
        'counts': {'kategori': len(kats), 'urun': len(urunler), 'qr': len(qrs), 'gorsel_dosyasi': len(files)},
        'data_sha256': _sha256(data_raw),
        'files': [{'path': p, 'sha256': _sha256(b), 'size': len(b)} for p, b in files.items()],
        'notes': notes,
        'excluded': ['kullanicilar', 'builder', 'siparis', 'yazici', 'musteri/tahsilat', 'lisans/odeme'],
    }
    buf = BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
        z.writestr('data.json', data_raw)
        for p, b in files.items(): z.writestr(p, b)
        for p, b in qr_pngs.items(): z.writestr(p, b)
    buf.seek(0)
    return buf, manifest


def _apply_fields(obj, src, fields, keep_existing=False):
    """Yedekteki değerleri model kolon tiplerine göre güvenle uygular."""
    cols = type(obj).__table__.columns
    for f in fields:
        if f not in src or src[f] is None:
            continue
        val, t = src[f], cols[f].type
        if isinstance(t, db.Boolean):
            val = _as_bool(val)
        elif isinstance(t, db.Integer):
            val = parse_int(val, None)
            if val is None: continue
        elif isinstance(t, db.Float):
            val = parse_price(val)
            if val is None: continue
        elif isinstance(t, db.JSON) or f == 'allergens':
            val = normalize_allergens(val)
        elif isinstance(t, db.Text):
            val = str(val)
        elif isinstance(t, db.String):
            val = str(val)[:t.length] if t.length else str(val)
        if keep_existing and val in ('', None) and getattr(obj, f):
            continue
        setattr(obj, f, val)


def _restore_image(ref, zf, names, slug, sub, report, uploaded):
    if not ref:
        return None
    if isinstance(ref, str):
        return ref
    kind = ref.get('kind')
    if kind == 'url':
        return ref.get('url') or None
    if kind == 'file':
        path = ref.get('path')
        if path not in names:
            report['eksik'].append(path or '?')
            return ref.get('url') or None
        raw = zf.read(path)
        if ref.get('sha256') and _sha256(raw) != ref['sha256']:
            raise ValueError(f'Görsel bütünlük hatası: {path}')
        ext = os.path.splitext(path)[1].lstrip('.').lower()
        if ext not in ALLOWED_EXT:
            ext = 'jpg'
        ctype = {'png': 'image/png', 'webp': 'image/webp', 'gif': 'image/gif'}.get(ext, 'image/jpeg')
        value = store_file(BytesIO(raw), slug, sub, f'{uuid.uuid4().hex}.{ext}', ctype)
        uploaded.append(value)
        report['gorsel'] += 1
        return value
    if kind == 'missing':
        report['eksik'].append(str(ref.get('value')))
    return None


@app.route('/r/<slug>/admin/menu_yedek')
@login_required
def t_menu_yedek(slug, tenant, me):
    try:
        buf, manifest = build_menu_backup(tenant, include_remote=(request.args.get('gorseller') == '1'))
        fname = f'menu_yedek_{slug}_{datetime.utcnow().strftime("%Y%m%d_%H%M%S")}.zip'
        return send_file(buf, as_attachment=True, download_name=fname, mimetype='application/zip', max_age=0)
    except Exception as e:
        print(f'Menü yedek hatası: {e}')
        err(f'Yedek oluşturulamadı: {e}')
        return redirect(url_for('t_yedek_sayfa', slug=slug))


@app.route('/r/<slug>/admin/menu_yukle', methods=['POST'])
@login_required
def t_menu_yukle(slug, tenant, me):
    back = redirect(url_for('t_yedek_sayfa', slug=slug))
    file = request.files.get('backup_file')
    if not file or not file.filename.lower().endswith('.zip'):
        err('Geçerli bir menü yedeği (.zip) seçin.'); return back

    mode = 'replace' if request.form.get('restore_mode') == 'replace' else 'merge'
    if mode == 'replace' and request.form.get('confirm_replace', '').strip().upper() != 'SIFIRLA':
        err('Sıfırlayarak yüklemek için onay kutusuna SIFIRLA yazın. Hiçbir şey değiştirilmedi.'); return back
    restore_settings = bool(request.form.get('restore_settings'))
    restore_qr = bool(request.form.get('restore_qr'))
    new_base = clean(request.form.get('yeni_alan_adi')).rstrip('/')
    if new_base and not re.match(r'^https?://[^/\s]+$', new_base, re.I):
        err('Yeni alan adı https://ornek.com biçiminde olmalı.'); return back

    # 1) Yedeği oku ve doğrula (veritabanına dokunmadan)
    try:
        zf = _open_backup_zip(file.stream)
        names = set(zf.namelist())
        manifest = json.loads(zf.read('manifest.json').decode('utf-8'))
        if manifest.get('type') != 'menu_full_backup':
            raise ValueError('Bu bir tam menü yedeği değil.')
        if int(manifest.get('version', 0)) > BACKUP_VERSION:
            raise ValueError('Yedek daha yeni bir sürümle alınmış; uygulamayı güncelleyin.')
        data_raw = zf.read('data.json')
        if manifest.get('data_sha256') and _sha256(data_raw) != manifest['data_sha256']:
            raise ValueError('data.json bütünlük kontrolü başarısız (dosya bozulmuş olabilir).')
        data = json.loads(data_raw.decode('utf-8'))
    except Exception as e:
        err(f'Yedek okunamadı: {e}'); return back

    old_slug = manifest.get('tenant_slug') or ''
    if old_slug and old_slug != slug and not request.form.get('confirm_other'):
        err(f'Bu yedek "{old_slug}" restoranına ait. Başka restorana yüklemek için '
            f'"Farklı restoran yedeği" kutusunu işaretleyin. Hiçbir şey değiştirilmedi.'); return back
    kats_in, urun_in = data.get('kategoriler') or [], data.get('urunler') or []
    if mode == 'replace' and not kats_in and not urun_in:
        err('Yedekte kategori/ürün yok; mevcut veriler korundu.'); return back

    # 2) Tek işlemde uygula: hata olursa tamamı geri alınır
    report = {'kat_yeni': 0, 'kat_guncel': 0, 'urun_yeni': 0, 'urun_guncel': 0, 'urun_atla': 0,
              'qr': 0, 'qr_atla': 0, 'gorsel': 0, 'eksik': []}
    uploaded = []
    try:
        if mode == 'replace':
            Urun.query.filter_by(tenant_id=tenant.id).delete(synchronize_session=False)
            Kategori.query.filter_by(tenant_id=tenant.id).delete(synchronize_session=False)
            if restore_qr:
                QRCodeItem.query.filter_by(tenant_id=tenant.id).delete(synchronize_session=False)
            db.session.flush()
        keep = (mode == 'merge')

        if restore_settings and data.get('tenant'):
            td = data['tenant']
            _apply_fields(tenant, td, BACKUP_TENANT_FIELDS, keep_existing=keep)
            for fld in ('logo', 'banner'):
                val = _restore_image(td.get(fld), zf, names, slug, 'ayarlar', report, uploaded)
                if val: setattr(tenant, fld, val)

        cat_by_name = {(k.isim or '').strip().lower(): k
                       for k in Kategori.query.filter_by(tenant_id=tenant.id).all()}
        cat_ref = {}
        for c in kats_in:
            nm = str(c.get('isim') or '').strip()
            if not nm:
                continue
            k = cat_by_name.get(nm.lower())
            if k:
                _apply_fields(k, c, BACKUP_KAT_FIELDS, keep_existing=keep); report['kat_guncel'] += 1
            else:
                k = Kategori(tenant_id=tenant.id, isim=nm[:80])
                _apply_fields(k, c, BACKUP_KAT_FIELDS)
                db.session.add(k); db.session.flush(); report['kat_yeni'] += 1
            for fld in ('resim', 'banner'):
                val = _restore_image(c.get(fld), zf, names, slug, 'kategoriler', report, uploaded)
                if val: setattr(k, fld, val)
            cat_by_name[nm.lower()] = k
            cat_ref[c.get('ref')] = k

        prod_by_key = {((u.kategori_id), (u.isim or '').strip().lower()): u
                       for u in Urun.query.filter_by(tenant_id=tenant.id).all()}
        for p in urun_in:
            nm = str(p.get('isim') or '').strip()
            k = cat_ref.get(p.get('kategori_ref'))
            fiyat = parse_price(p.get('fiyat'))
            if not nm or not k or fiyat is None or fiyat < 0:
                report['urun_atla'] += 1
                continue
            u = prod_by_key.get((k.id, nm.lower()))
            if u:
                _apply_fields(u, p, BACKUP_URUN_FIELDS, keep_existing=keep); report['urun_guncel'] += 1
            else:
                u = Urun(tenant_id=tenant.id, kategori_id=k.id, isim=nm[:120], fiyat=fiyat)
                _apply_fields(u, p, BACKUP_URUN_FIELDS)
                db.session.add(u); report['urun_yeni'] += 1
            u.kategori_id = k.id
            u.fiyat = fiyat
            val = _restore_image(p.get('resim'), zf, names, slug, 'urunler', report, uploaded)
            if val: u.resim = val
            prod_by_key[(k.id, nm.lower())] = u

        if restore_qr:
            seen = {(q.isim, q.hedef_url) for q in QRCodeItem.query.filter_by(tenant_id=tenant.id).all()}
            for q in data.get('qrcodes') or []:
                url = remap_menu_url(str(q.get('hedef_url') or ''), old_slug, slug, new_base)
                isim = str(q.get('isim') or 'QR')[:100]
                if not re.match(r'^https?://', url, re.I) or len(url) > 255 or (isim, url) in seen:
                    report['qr_atla'] += 1
                    continue
                seen.add((isim, url))
                db.session.add(QRCodeItem(
                    tenant_id=tenant.id, isim=isim, hedef_url=url, dosya=f'{uuid.uuid4().hex}.png',
                    kilitli=_as_bool(q.get('kilitli'), True), silme_hazir=False,
                    renk_on=safe_color(q.get('renk_on'), '#000000'),
                    renk_arka=safe_color(q.get('renk_arka'), '#ffffff'),
                    logo_var=_as_bool(q.get('logo_var'), False)))
                report['qr'] += 1

        stamp_price_update(tenant)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        for u_ in uploaded:                       # yarım kalan yüklemeleri temizle
            delete_stored_image(u_, slug)
        print(f'Menü geri yükleme hatası: {e}')
        msg = str(e)
        if 'foreign key' in msg.lower() or 'integrity' in msg.lower():
            msg = ('Bu restoranda sipariş/builder gibi bağlı kayıtlar var; "sıfırla" yapılamadı. '
                   '"Birleştir" modunu kullanın.')
        err(f'Geri yükleme BAŞARISIZ, mevcut verileriniz değişmedi: {msg}')
        return back

    ok(f'Geri yüklendi ({"sıfırlayarak" if mode == "replace" else "birleştirerek"}): '
       f'{report["kat_yeni"]} yeni / {report["kat_guncel"]} güncellenen kategori, '
       f'{report["urun_yeni"]} yeni / {report["urun_guncel"]} güncellenen ürün, '
       f'{report["qr"]} QR, {report["gorsel"]} görsel yüklendi.')
    if report['urun_atla']:
        err(f'{report["urun_atla"]} ürün atlandı (ad/fiyat/kategori geçersiz).')
    if report['eksik']:
        err('Pakette bulunamayan görseller: ' + ', '.join(report['eksik'][:8]) +
            (' ...' if len(report['eksik']) > 8 else ''))
    return back


_YEDEK_HTML = '''<!doctype html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Yedekleme - {{ tenant.restoran_adi }}</title>
<style>
:root{--bg:#fff;--fg:#1d1d1f;--card:#f5f5f7;--bd:#d2d2d7;--ac:#c77d00}
@media (prefers-color-scheme:dark){:root{--bg:#111;--fg:#f2f2f2;--card:#1c1c1e;--bd:#3a3a3c;--ac:#ffb020}}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif}
main{max-width:760px;margin:0 auto;padding:20px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:16px;margin:14px 0}
h1{font-size:22px}h2{font-size:17px;margin:0 0 8px}
a.btn,button{display:inline-block;background:var(--ac);color:#000;border:0;border-radius:8px;padding:10px 14px;font-weight:600;text-decoration:none;cursor:pointer}
label{display:block;margin:8px 0}input[type=text],input[type=file]{width:100%;box-sizing:border-box;padding:8px;border:1px solid var(--bd);border-radius:8px;background:var(--bg);color:var(--fg)}
.msg{padding:10px 12px;border-radius:8px;margin:8px 0}.success{background:#1f7a3a33}.error{background:#c0392b33}.warning{background:#d3a40033}
small{opacity:.75}
</style></head><body><main>
<p><a href="{{ url_for('t_admin', slug=tenant.slug) }}">← Panele dön</a></p>
<h1>Menü Yedekleme / Geri Yükleme</h1>
{% for cat, m in msgs %}<div class="msg {{ cat }}">{{ m }}</div>{% endfor %}
<div class="card"><h2>Mevcut veri</h2>
{{ stats.kat }} kategori · {{ stats.urun }} ürün · {{ stats.qr }} QR kod · Depolama: <b>{{ mode }}</b></div>

<div class="card"><h2>1) Yedek al</h2>
<p><a class="btn" href="{{ url_for('t_menu_yedek', slug=tenant.slug) }}">Yedeği indir (.zip)</a></p>
<p><a href="{{ url_for('t_menu_yedek', slug=tenant.slug, gorseller=1) }}">Görselleri de pakete dahil et</a><br>
<small>Başka sunucuya/depoya taşırken bunu kullanın. Vercel'de yanıt sınırı ~4,5 MB olduğundan büyük menülerde görseller pakete girmeyebilir (rapor edilir).
Kullanıcılar, sipariş, yazıcı ve builder yedeğe dahil değildir.</small></p></div>

<div class="card"><h2>2) Yedeği geri yükle</h2>
<form method="post" action="{{ url_for('t_menu_yukle', slug=tenant.slug) }}" enctype="multipart/form-data">
<label>Yedek dosyası (.zip)<input type="file" name="backup_file" accept=".zip" required></label>
<label><input type="radio" name="restore_mode" value="merge" checked> <b>Birleştir</b> – mevcutları koru; aynı adlı kategori/ürünleri güncelle, yenileri ekle (hiçbir şey silinmez)</label>
<label><input type="radio" name="restore_mode" value="replace"> <b>Sıfırla ve yükle</b> – bu restoranın kategori/ürün (ve QR) verisini silip yedekten yeniden kur</label>
<label>Sıfırla seçtiyseniz onay için <b>SIFIRLA</b> yazın<input type="text" name="confirm_replace" autocomplete="off"></label>
<label><input type="checkbox" name="restore_settings" value="1" checked> Restoran ayarlarını (ad, tema, saatler, logo/banner…) da yükle</label>
<label><input type="checkbox" name="restore_qr" value="1" checked> QR kodları da yükle</label>
<label><input type="checkbox" name="confirm_other" value="1"> Farklı bir restoranın yedeği (bilerek yüklüyorum)</label>
<label>Yeni alan adı (isteğe bağlı) – QR bağlantılarını bu adrese çevirir<input type="text" name="yeni_alan_adi" placeholder="https://menu.ornek.com"></label>
<p><button type="submit">Geri yükle</button></p>
<small>İşlem tek seferde yapılır; hata olursa mevcut verileriniz değişmeden kalır. Sıfırlamadan önce yedek almanız önerilir.</small>
</form></div>
</main></body></html>'''


@app.route('/r/<slug>/admin/yedek')
@login_required
def t_yedek_sayfa(slug, tenant, me):
    stats = {'kat': Kategori.query.filter_by(tenant_id=tenant.id).count(),
             'urun': Urun.query.filter_by(tenant_id=tenant.id).count(),
             'qr': QRCodeItem.query.filter_by(tenant_id=tenant.id).count()}
    return render_template_string(_YEDEK_HTML, tenant=tenant, stats=stats, mode=storage_mode(),
                                  msgs=get_flashed_messages(with_categories=True))


# API Endpoints for Admin Data Integration
@app.route('/api/tenant/<slug>')
def api_tenant(slug):
    """Get tenant information for mobile app"""
    tenant = Tenant.query.filter_by(slug=slug, aktif=True).first_or_404()
    return jsonify({
        'restoran_adi': tenant.restoran_adi,
        'restoran_adi_en': tenant.restoran_adi_en or tenant.restoran_adi,
        'splash_text': tenant.splash_text,
        'acilis_saati': tenant.acilis_saati,
        'kapanis_saati': tenant.kapanis_saati,
        'whatsapp': tenant.whatsapp,
        'instagram': tenant.instagram,
        'konum_url': tenant.konum_url,
        'logo': tenant.logo,
        'tema': tenant.tema,
        'kdv_dahil': tenant.kdv_dahil,
        'son_fiyat_guncelleme': tenant.son_fiyat_guncelleme.isoformat() if tenant.son_fiyat_guncelleme else None
    })

@app.route('/api/categories/<slug>')
def api_categories(slug):
    """Get categories for mobile app"""
    tenant = Tenant.query.filter_by(slug=slug, aktif=True).first_or_404()
    categories = Kategori.query.filter_by(tenant_id=tenant.id, durum=True).order_by(Kategori.sira, Kategori.id.desc()).all()
    
    result = []
    for cat in categories:
        result.append({
            'id': cat.id,
            'isim': cat.isim,
            'isim_en': cat.isim_en or cat.isim,
            'resim': cat.resim,
            'banner': cat.banner,
            'sira': cat.sira,
            'urunler': len([u for u in cat.urunler if u.durum])
        })
    
    return jsonify(result)

@app.route('/api/products/<slug>')
def api_products(slug):
    """Get products for mobile app"""
    tenant = Tenant.query.filter_by(slug=slug, aktif=True).first_or_404()
    products = Urun.query.filter_by(tenant_id=tenant.id, durum=True).order_by(Urun.sira, Urun.id).all()
    return jsonify([product_to_dict(prod) for prod in products])

@app.route('/api/featured/<slug>')
def api_featured(slug):
    """Get featured products for mobile app"""
    tenant = Tenant.query.filter_by(slug=slug, aktif=True).first_or_404()
    products = Urun.query.filter_by(tenant_id=tenant.id, durum=True, one_cikan=True).order_by(Urun.sira, Urun.id).all()
    
    result = []
    for prod in products:
        result.append({
            'id': prod.id,
            'kategori_id': prod.kategori_id,
            'isim': prod.isim,
            'isim_en': prod.isim_en or prod.isim,
            'fiyat': prod.fiyat,
            'resim': prod.resim,
            'badge_yeni': prod.badge_yeni,
            'badge_populer': prod.badge_populer,
            'badge_acili': prod.badge_acili
        })
    
    return jsonify(result)


@app.errorhandler(413)
def too_large(e):
    err('Dosya çok büyük. Lütfen daha küçük bir görsel yükleyin (önerilen: 4 MB altı).')
    return redirect(request.referrer or '/')


if __name__ == '__main__':
    app.run(debug=False, host='0.0.0.0', port=5000)

# Vercel için WSGI uygulamasını dışa aktar
app = app
