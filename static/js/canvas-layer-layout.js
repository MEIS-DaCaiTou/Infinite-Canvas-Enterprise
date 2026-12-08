/* Result placement uses its final display dimensions, before image loading. */
(function(root){
    function freeRect(candidate,occupied,gap=160){
        const result={...candidate}, {width,height}=result;
        let collision;
        do{
            collision=occupied.find(r=>result.x<r.x+r.width+gap/2 && result.x+width+gap/2>r.x && result.y<r.y+r.height+100 && result.y+height+100>r.y);
            if(collision)result.y=collision.y+collision.height+100;
        }while(collision);
        return result;
    }
    function resultRect(source,document,occupied,gap=160){
        const width=source.width,height=Math.round(width*document.height/document.width);
        return freeRect({x:source.x+source.width+gap,y:source.y,width,height},occupied,gap);
    }
    function frame(source,result,viewport){
        const left=Math.min(source.x,result.x),right=Math.max(source.x+source.width,result.x+result.width),top=Math.min(source.y,result.y),bottom=Math.max(source.y+source.height,result.y+result.height);
        return {x:(left+right)/2,y:(top+bottom)/2,scale:Math.min(viewport.scale,(viewport.width-100)/(right-left+80),(viewport.height-220)/(bottom-top+80))};
    }
    // Screen pixels, independent of canvas zoom and the image's native resolution.
    function detachAt(rect,point,gap=24){
        const x=rect.x ?? rect.left,y=rect.y ?? rect.top;
        return Math.max(x-point.x,point.x-x-rect.width,y-point.y,point.y-y-rect.height)>gap;
    }
    function attachRect(board,target,source,sourceSize,maxRatio=.8){
        const sx=board.width/target.width,sy=board.height/target.height;
        let width=sourceSize?.width || source.width*sx,height=sourceSize?.height || source.height*sy;
        const inner={x:board.width*(1-maxRatio)/2,y:board.height*(1-maxRatio)/2,width:board.width*maxRatio,height:board.height*maxRatio};
        const fit=Math.min(1,inner.width/width,inner.height/height);width*=fit;height*=fit;
        const clamp=(v,min,max)=>Math.max(min,Math.min(max,v));
        return {x:clamp((source.x+source.width/2-target.x)*sx-width/2,inner.x,inner.x+inner.width-width),
            y:clamp((source.y+source.height/2-target.y)*sy-height/2,inner.y,inner.y+inner.height-height),width,height};
    }
    const api={freeRect,resultRect,frame,detachAt,attachRect};root.CanvasLayerLayout=api;if(typeof module!=='undefined')module.exports=api;
})(typeof window!=='undefined'?window:globalThis);
