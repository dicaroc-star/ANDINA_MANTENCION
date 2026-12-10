"""Etiqueta industrial con QR individual para identificar el activo y abrir su ficha."""
from io import BytesIO
from urllib.parse import urlencode
import qrcode
from PIL import Image, ImageDraw, ImageFont

def report_url(origin,code):
    return origin.rstrip('/')+'/?'+urlencode(dict(reportar=code))

def image(origin,code):
    qr=qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M,box_size=8,border=4)
    qr.add_data(report_url(origin,code))
    qr.make(fit=True)
    qr.box_size=max(8,520//(qr.modules_count+2*qr.border))
    symbol=qr.make_image(fill_color='black',back_color='white').convert('RGB')
    w=max(600,symbol.width+48)
    h=160+symbol.height+155
    green='#103c3b'
    label=Image.new('RGB',(w,h),'white')
    d=ImageDraw.Draw(label)
    d.rounded_rectangle((5,5,w-6,h-6),radius=28,outline=green,width=8)
    d.rounded_rectangle((18,18,w-19,145),radius=20,fill=green)
    # Reproduce the official AM vector mark at integer scale.
    x,y=34,34
    d.rounded_rectangle((x+2,y+2,x+98,y+98),radius=26,fill=green,outline='#70c4ac',width=2)
    d.line([(x+15,y+70),(x+33,y+29),(x+51,y+70)],fill='#9ce8cb',width=7,joint='curve')
    d.line([(x+23,y+53),(x+43,y+53)],fill='#9ce8cb',width=7)
    d.line([(x+53,y+70),(x+53,y+31),(x+68,y+51),(x+83,y+31),(x+83,y+70)],fill='white',width=7,joint='curve')
    d.ellipse((x+75,y+12,x+85,y+22),fill='#ffbd78')
    def font(size):
        return ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', size=size)
    def fitted(text,size,maxwidth):
        while size>10 and d.textlength(text,font=font(size))>maxwidth:
            size-=1
        return font(size)
    title='Andina Mantención'
    d.text((150,52),title,font=fitted(title,44,w-180),fill='white')
    d.text((150,98),'Gestión de activos',font=font(28),fill='#9ce8cb')
    label.paste(symbol,((w-symbol.width)//2,160))
    d.rounded_rectangle((24,h-135,w-25,h-24),radius=18,fill=green)
    d.text((w//2,h-112),'ESCANEA PARA VER LA FICHA DEL ACTIVO',font=fitted('ESCANEA PARA VER LA FICHA DEL ACTIVO',32,w-70),fill='white',anchor='mt')
    asset='ACTIVO: '+str(code)
    d.text((w//2,h-65),asset,font=fitted(asset,38,w-70),fill='#ffbd78',anchor='mt')
    out=BytesIO()
    label.save(out,format='PNG',dpi=(300,300))
    return out.getvalue()
