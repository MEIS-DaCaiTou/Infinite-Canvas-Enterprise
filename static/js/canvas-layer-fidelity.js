// Work front to back. Never copy visible text onto the object behind it.
// A covered pixel keeps the supplier's inpainted value for subsequent moves.
(function(root){
    function restorePixels(source, covered, stride, pixels, x, y, width, base){
        for(let i=0; i<pixels.length; i+=4){
            const n=i/4, pos=(y+Math.floor(n/width))*stride+x+n%width;
            const alpha=pixels[i+3];
            if(covered[pos] || (!base && alpha===0)) continue;
            const src=pos*4;
            if(source[src+3]!==255) continue;
            if(base || alpha>=128){
                pixels[i]=source[src];
                pixels[i+1]=source[src+1];
                pixels[i+2]=source[src+2];
            }
            // Even soft edges must not stamp the foreground on the backing.
            if(alpha) covered[pos]=1;
        }
    }

    async function restore(doc, load, upload, active, nativeSize=true){
        if(doc.layers.length<2 || !doc.source?.url || doc.layers.some(l=>l.needsPlacement))
            return doc;
        const source=await load(doc.source.url);
        // OCR lines can contain absolute coordinates in the model's space.
        nativeSize=nativeSize && !doc.layers.some(l=>l.asset.text_recognition);
        const w=nativeSize?source.naturalWidth:doc.width, h=nativeSize?source.naturalHeight:doc.height;
        if(!w || !h || !source.naturalHeight || Math.abs(source.naturalWidth*h/source.naturalHeight/w-1)>.01 || w*h>16777216 || Math.abs(w*doc.height/h/doc.width-1)>.01)
            throw new Error('Incompatible source size');
        const result=structuredClone(doc);
        result.width=w;result.height=h;
        const surface=document.createElement('canvas');
        const ctx=surface.getContext('2d',{willReadFrequently:true});
        function raster(img,width,height){
            surface.width=width;surface.height=height;
            ctx.drawImage(img,0,0,width,height);
            return ctx.getImageData(0,0,width,height);
        }
        const original=raster(source,w,h).data, covered=new Uint8Array(w*h);
        for(let i=result.layers.length-1;i>=0;i--){
            const l=result.layers[i];
            const x=Math.round(l.x*w/doc.width),y=Math.round(l.y*h/doc.height);
            const width=Math.round((l.x+l.width)*w/doc.width)-x;
            const height=Math.round((l.y+l.height)*h/doc.height)-y;
            if(x<0 || y<0 || width<=0 || height<=0 || x+width>w || y+height>h)
                throw new Error('Invalid layer placement');
            if(!active()) return doc;
            const data=raster(await load(l.asset.url),width,height);
            if(i && !data.data.some((v,k)=>k%4===3 && v<255))
                throw new Error('No cutout mask');
            restorePixels(original,covered,w,data.data,x,y,width,i===0);
            ctx.putImageData(data,0,0);
            if(!active()) return doc;
            const file=await upload(surface.toDataURL('image/png'),'layer-'+i+'.png');
            if(!file?.url) throw new Error('Missing layer asset');
            Object.assign(l,{x,y,width,height});
            const {z_index,bounding_box,text_recognition}=l.asset;
            if(bounding_box?.absolute && (w!==doc.width || h!==doc.height))
                bounding_box.absolute=[x,y,x+width,y+height];
            l.asset={...file,z_index,bounding_box,text_recognition,kind:'image',width,height,natural_w:width,natural_h:height};
        }
        result.originalPixels=true;
        return result;
    }
    root.CanvasLayerFidelity={restore,restorePixels};
    if(typeof module!=='undefined') module.exports=root.CanvasLayerFidelity;
})(typeof window!=='undefined'?window:globalThis);
